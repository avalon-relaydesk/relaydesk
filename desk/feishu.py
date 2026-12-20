"""Dedicated Feishu WebSocket ingress and durable same-topic delivery for RelayDesk."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import stat
import threading
import time
from urllib.parse import urlencode
import uuid

from .public_text import PRIVATE_MATERIAL
from . import admin
from .fs_compat import ensure_private_dir
from .owner import installation_owner
from .runtime import OwnerBusy, owner_file
from .sqlite_compat import configure_connection
from .store import ACTION_LABELS, Fault, timestamp
from .worker import Client, RemoteError, VERSION_GOALS


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Config:
    app_id: str
    app_secret: str
    owner_open_id: str
    chat_ids: list
    target: str = "backend"
    scope: str = "demo"
    hint: str = "relay-sample"
    relay_port: int = 8765

    def validate(self):
        def ident(value, prefix):
            return isinstance(value, str) and re.fullmatch(prefix + r"[A-Za-z0-9_-]{1,160}", value)

        if not (
            ident(self.app_id, "cli_")
            and ident(self.owner_open_id, "ou_")
            and isinstance(self.app_secret, str)
            and self.app_secret.strip()
            and isinstance(self.chat_ids, list)
            and self.chat_ids
            and all(ident(chat, "oc_") for chat in self.chat_ids)
        ):
            raise ValueError("请配置专用应用凭据、机主的 open_id 以及允许回传的 chat_id")
        if not all(
            isinstance(v, str) and 0 < len(v.strip()) <= 128 for v in (self.scope, self.target, self.hint)
        ):
            raise ValueError("默认项目、目标和线索不能为空")
        if type(self.relay_port) is not int or not 0 < self.relay_port <= 65535:
            raise ValueError("本机中继端口无效")
        return self

    @classmethod
    def load(cls, path):
        path = Path(path)
        if path.is_symlink():
            raise ValueError("飞书配置文件不得为符号链接")
        if os.name == "posix" and (path.stat().st_mode & 0o077):
            raise ValueError("飞书配置文件须由当前用户独占，请设置权限 600")
        return cls(**json.loads(path.read_text(encoding="utf-8-sig"))).validate()


MEMBER_NAMES = {"后端codex": "backend", "后端": "backend", "codex": "backend", "backend": "backend",
                "expert": "expert", "hermes": "expert", "云端成员": "guest"}
NAMES = r"(后端\s*Codex|后端|Codex|backend|Expert|Hermes|云端成员|[a-z][a-z0-9_-]{0,47})"
NATURAL_PAIR = re.compile(r"^(?:请\s*(?:让\s*)?|让\s*)@?" + NAMES +
                          r"\s*(?:和|跟|与|、)\s*@?" + NAMES +
                          r"\s*(?:一起|共同|帮我)?\s*[，,:：]?\s*(.+)$", re.I)


def _parse_rt_command(text):
    parts = text.split(maxsplit=3)
    if len(parts) == 1 or (len(parts) == 2 and parts[1].lower() in {"list", "open"}):
        return {"command": "rt_list", "status": "open", "goal": text}
    if len(parts) == 2 and parts[1].lower() == "all":
        return {"command": "rt_list", "status": "all", "goal": text}
    if len(parts) >= 2 and parts[1].lower() in {"interject", "steer"}:
        if len(parts) < 4 or not parts[3].strip():
            raise ValueError("格式示例：/rt；/rt interject <圆桌ID前缀> <插话内容>")
        prefix = parts[2].strip()
        if not re.fullmatch(r"[0-9a-fA-F-]{4,24}", prefix):
            raise ValueError("圆桌 ID 前缀须为 4 至 24 位十六进制前缀（例如前 8 位）")
        steer_text = parts[3].strip()
        if len(steer_text) > 4000:
            raise ValueError("插话内容须在 4000 字以内")
        return {
            "command": "rt_interject",
            "id_prefix": prefix.lower(),
            "text": steer_text,
            "goal": f"/rt interject {prefix}",
        }
    raise ValueError("格式示例：/rt；/rt interject <圆桌ID前缀> <插话内容>")


def _parse_handoff_command(text):
    parts = text.split()
    if len(parts) == 1 or (len(parts) == 2 and parts[1].lower() == "list"):
        return {"command": "handoff_list", "project": None, "goal": "/handoff"}
    if len(parts) == 2:
        project = parts[1].strip()
        if not re.fullmatch(r"[a-zA-Z0-9\u4e00-\u9fff][a-zA-Z0-9\u4e00-\u9fff._:/-]{0,79}", project):
            raise ValueError("项目别名格式无效")
        return {"command": "handoff_list", "project": project, "goal": f"/handoff {project}"}
    raise ValueError("格式示例：/handoff 或 /handoff <项目别名>")


def parse_command(text, cfg):
    """Only a dedicated syntax can declare a sensitive action, which still needs approval."""
    text = text.strip()
    if PRIVATE_MATERIAL.search(text):
        raise ValueError("文字中含私人路径、会话标识或凭据，请改用公开项目别名和任务描述")
    if not text or len(text) > 5000:
        raise ValueError("任务内容须在 1 到 5000 字以内")
    head = text.split(maxsplit=1)[0]
    if head == "/rt":
        return _parse_rt_command(text)
    if head == "/handoff":
        return _parse_handoff_command(text)
    pair = NATURAL_PAIR.fullmatch(text)
    if pair:
        lead, peer, question = pair.groups()
        lead, peer = (MEMBER_NAMES.get(re.sub(r"\s+", "", n).casefold(), n.casefold()) for n in (lead, peer))
        text = f"会商 {lead} {peer} {question.strip()}"
    target, action, version, peer = cfg.target, "inspect", "v1", None
    if text.split(maxsplit=1)[0] in {"会商", "派给", "审批派单"}:
        op = text.split(maxsplit=1)[0]
        fields = text.split(maxsplit={"会商": 3, "派给": 2, "审批派单": 4}[op])
        if op == "会商" and len(fields) == 4:
            _, target, peer, goal = fields
            if target == peer:
                raise ValueError("会商需要两个不同的成员")
        elif op == "派给" and len(fields) == 3:
            _, target, goal = fields
        elif op == "审批派单" and len(fields) == 5:
            _, target, action, version, goal = fields
            if action not in ACTION_LABELS or action == "inspect" or len(version) > 128:
                raise ValueError("审批派单需要有效的受控动作和版本")
        else:
            raise ValueError(
                "格式示例：会商 backend expert 问题；派给 backend 问题；审批派单 backend release v2 目标"
            )
    else:
        goal = text
    if not all(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", x) for x in [target] + ([peer] if peer else [])):
        raise ValueError("接单成员须使用 RelayDesk 身份名")
    fixture = not peer and action == "inspect" and goal.rstrip("。.!！").casefold() in VERSION_GOALS
    cmd = dict(
        target=target,
        action=action,
        version=version,
        hint=cfg.hint,
        context="",
        goal=goal,
        acceptance="返回版本及校验摘要" if fixture else "在本帖返回结论和依据",
    )
    if peer:
        cmd["peer"] = peer
    elif action == "inspect" and not fixture:
        cmd["mode"] = "question"
    return cmd


SCHEMA = """
CREATE TABLE IF NOT EXISTS binding (id INTEGER PRIMARY KEY CHECK(id=1), app TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS topics(chat TEXT NOT NULL,root TEXT NOT NULL,title TEXT NOT NULL,
                                    PRIMARY KEY(chat,root));
CREATE TABLE IF NOT EXISTS ingress(mid TEXT PRIMARY KEY,chat TEXT NOT NULL,root TEXT NOT NULL,
    topic TEXT, owner TEXT,scope TEXT,cmd TEXT, reason TEXT, at TEXT NOT NULL,
    thread TEXT, task TEXT, card TEXT, initial TEXT, first_attempt REAL,
    fingerprint TEXT, current_decision TEXT, decision_task TEXT, decision_action TEXT, decision_version TEXT, closed INTEGER NOT NULL DEFAULT 0, touched TEXT,
    last_error TEXT,retry_at REAL NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS feishu_pending ON ingress(closed,retry_at);
CREATE INDEX IF NOT EXISTS feishu_card ON ingress(card);
CREATE TABLE IF NOT EXISTS clicks(decision TEXT PRIMARY KEY, mid TEXT NOT NULL,task TEXT NOT NULL,
    action TEXT NOT NULL,version TEXT NOT NULL,approve INTEGER NOT NULL,state TEXT NOT NULL);
"""
PHASE = {
    "queued": "等待接单",
    "accepted": "已接单",
    "running": "执行中",
    "waiting_peer": "等待另一位成员回复",
    "decision": "等待机主决定",
    "succeeded": "已交付",
    "failed": "已结束",
    "clarification": "请在协作台私下澄清项目",
}


def plain(s):
    return {"tag": "plain_text", "content": s}




def public_summary(s):
    # Shared cards omit session metadata, artifact bodies and private clarifications.
    return PRIVATE_MATERIAL.sub("[已隐藏]", s)[:1200]


def render_command_card(title, lines):
    return {
        "config": {"update_multi": True},
        "header": {"title": plain(title)},
        "elements": [{"tag": "div", "text": plain(line)} for line in lines if line],
    }


def render(row, root_task=None, task=None, messages=()):
    elements = []

    def line(s):
        elements.append({"tag": "div", "text": plain(s)})

    if row["reason"]:
        title = "派单未受理"
        line(row["reason"])
    else:
        status = task["status"]
        title = PHASE.get(status, "状态已更新")
        cmd = json.loads(row["cmd"])
        participants = "、".join(filter(None, (root_task["target"], cmd.get("peer"))))
        line(f"{participants} · {public_summary(root_task['goal'])}")
        line(f"协作帖 {row['thread']}\n任务 {row['task']}")
        if task["id"] != root_task["id"]:
            label = "提出问题" if task["discussion"]["stage"] == "ask" else "回答问题"
            line(f"当前由 {task['target']} {label}")
            if status == "decision":
                line(f"待审批子任务 {task['id']}")
        last = next(
            (m for m in reversed(messages) if m.get("task_id") == task["id"] and m["kind"] == status), {}
        )
        if status in {"succeeded", "failed", "decision"} and last.get("text"):
            conclusion = (last.get("details") or {}).get("conclusion") if status == "succeeded" else None
            line(public_summary(conclusion if isinstance(conclusion, str) and conclusion else last["text"]))
        if status == "decision" and last:
            value = dict(
                task=task["id"], action=task["action"], version=task["version"], decision=last["id"]
            )
            line(f"待确认动作「{ACTION_LABELS[task['action']]}」 · 版本 {public_summary(task['version'])}")
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "type": "primary" if approve else "danger",
                            "text": plain(label),
                            "value": {**value, "approve": approve},
                        }
                        for approve, label in [(True, "批准"), (False, "拒绝")]
                    ],
                }
            )
    return {"config": {"update_multi": True}, "header": {"title": plain(title)}, "elements": elements}


class Bridge:
    def __init__(self, state, config, relay, transport, clock=time.time):
        self.path = Path(state) / "feishu.sqlite"
        ensure_private_dir(self.path.parent, parents=True, exist_ok=True)
        self.cfg, self.relay, self.transport, self.clock = config.validate(), relay, transport, clock
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            configure_connection(db, self.path, timeout_ms=10000, set_journal=True)
            with db:
                db.executescript(SCHEMA)
                db.execute("INSERT OR IGNORE INTO binding VALUES(1,?)", (config.app_id,))
                if db.execute("SELECT app FROM binding").fetchone()[0] != config.app_id:
                    raise ValueError("此状态目录已绑定另一飞书应用")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            configure_connection(db, self.path, timeout_ms=10000, set_journal=False)
            with db:
                yield db

    def receive(self, packet):
        header, event = packet.get("header", {}), packet.get("event", {})
        msg, sender = event.get("message", {}), event.get("sender", {})
        if (
            header.get("app_id") != self.cfg.app_id
            or sender.get("sender_type") != "user"
            or msg.get("message_type") != "text"
        ):
            return
        mid, chat = msg.get("message_id"), msg.get("chat_id")
        if not mid or not chat:
            return
        root = msg.get("root_id") or msg.get("parent_id") or mid
        owner = sender.get("sender_id", {}).get("open_id")
        denied = owner != self.cfg.owner_open_id or chat not in self.cfg.chat_ids
        cmd, reason, title = None, "身份或会话未经绑定" if denied else None, ""
        if not denied:
            try:
                body = json.loads(msg["content"])["text"]
                for mention in msg.get("mentions") or []:
                    if mention.get("key"):
                        body = body.replace(mention["key"], "").strip()
                cmd = parse_command(body, self.cfg)
                title = "飞书 · " + public_summary(cmd["goal"])[:110]
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                reason = str(exc) if type(exc) is ValueError else "请发送一条文字任务"
        with self.db() as db:
            if cmd and "command" not in cmd:
                db.execute("INSERT OR IGNORE INTO topics VALUES(?,?,?)", (chat, root, title))
            db.execute(
                "INSERT OR IGNORE INTO ingress(mid,chat,root,topic,owner,scope,cmd,reason,at,closed) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    mid,
                    chat,
                    root,
                    msg.get("thread_id"),
                    owner if not denied else None,
                    self.cfg.scope,
                    json.dumps(cmd, ensure_ascii=False) if cmd else None,
                    reason,
                    timestamp(),
                    denied,
                ),
            )

    def update(self, mid, **values):
        with self.db() as db:
            db.execute(
                "UPDATE ingress SET " + ",".join(k + "=?" for k in values) + " WHERE mid=?",
                (*values.values(), mid),
            )

    def row(self, mid):
        with self.db() as db:
            return db.execute("SELECT * FROM ingress WHERE mid=?", (mid,)).fetchone()

    def dispatch(self, row):
        with self.db() as db:
            title = db.execute(
                "SELECT title FROM topics WHERE chat=? AND root=?", (row["chat"], row["root"])
            ).fetchone()[0]
        thread = self.relay.call(
            "/api/threads",
            {
                "scope": row["scope"],
                "title": title,
                "key": "feishu-topic-" + digest(self.cfg.app_id, row["chat"], row["root"]),
            },
        )["id"]
        task = self.relay.call(
            f"/api/threads/{thread}/tasks",
            {**json.loads(row["cmd"]), "key": "feishu-task-" + digest(self.cfg.app_id, row["mid"])},
        )["id"]
        self.update(row["mid"], thread=thread, task=task)
        return self.row(row["mid"])

    def _deliver_card(self, row, card):
        mid = row["mid"]
        serialized = json.dumps(card, ensure_ascii=False, sort_keys=True)
        fp = digest(serialized)
        if not row["card"]:
            # Persist identical request contents across timeout, crash and provider retries.
            if row["initial"] is None:
                self.update(mid, initial=serialized, first_attempt=self.clock())
                row = self.row(mid)
            if self.clock() - row["first_attempt"] >= 55 * 60:
                self.update(
                    mid, closed=1, last_error="首次发送结果不明，已超过安全重试窗口，请核对飞书原话题"
                )
                return False
            remote = self.transport.reply(
                mid, row["initial"], str(uuid.uuid5(uuid.NAMESPACE_URL, self.cfg.app_id + "/" + mid))
            )
            self.update(
                mid, card=remote, fingerprint=digest(row["initial"]), touched=timestamp(), last_error=None
            )
            row = self.row(mid)
        if row["fingerprint"] != fp:
            self.transport.patch(row["card"], serialized)
            self.update(mid, fingerprint=fp, touched=timestamp(), last_error=None)
        return True

    def execute_owner_command(self, row, cmd):
        op = cmd["command"]
        if op == "rt_list":
            status = cmd.get("status", "open")
            data = self.relay.call("/api/roundtables?" + urlencode({"status": status}))
            items = data.get("roundtables", [])
            if not items:
                label = "全部" if status == "all" else "开放中"
                return render_command_card("Avalon 圆桌列表", [f"当前没有{label}的圆桌讨论。"])
            lines = []
            for rt in items[:10]:
                ai = "、".join(
                    p["actor"] for p in rt.get("participants", []) if p.get("role") == "participant"
                ) or "-"
                nxt = rt.get("next_speaker") or "-"
                lines.append(
                    f"[{rt['id'][:8]}] {public_summary(rt['topic'])}\n"
                    f"状态：{rt['status']} · 第 {rt.get('round_number', 1)} 轮 · 成员：{ai} · 待发言：{nxt} · 发言数：{rt.get('turn_count', 0)}"
                )
            lines.append("插话引导：/rt interject <ID前缀> <插话内容>")
            return render_command_card(f"Avalon 圆桌（{len(items)}）", lines)
        if op == "rt_interject":
            prefix = cmd["id_prefix"]
            all_rts = self.relay.call("/api/roundtables?status=all").get("roundtables", [])
            active = [
                rt for rt in all_rts
                if rt["id"].lower().startswith(prefix) and rt.get("status") in {"open", "paused"}
            ]
            if not active:
                matched = [rt for rt in all_rts if rt["id"].lower().startswith(prefix)]
                if matched:
                    return render_command_card(
                        "圆桌插话未执行",
                        [f"圆桌 [{matched[0]['id'][:8]}] 已结束（{matched[0]['status']}），不能再追加插话。"],
                    )
                return render_command_card(
                    "圆桌插话未执行",
                    [f"未找到前缀为 {prefix} 的开放圆桌，请先发送 /rt 查看列表。"],
                )
            if len(active) > 1:
                choices = "、".join(rt["id"][:12] for rt in active[:5])
                return render_command_card(
                    "圆桌前缀不唯一",
                    [f"匹配到多个圆桌（{choices}），请提供更长前缀。"],
                )
            target = active[0]
            updated = self.relay.call(
                f"/api/roundtables/{target['id']}/interject",
                {
                    "action": "steer",
                    "text": cmd["text"],
                    "key": "feishu-rt-" + digest(self.cfg.app_id, row["mid"]),
                },
            )
            return render_command_card(
                "已向圆桌发送主持插话",
                [
                    f"[{updated['id'][:8]}] {public_summary(updated['topic'])}",
                    f"插话内容：{public_summary(cmd['text'])}",
                    f"状态：{updated['status']} · 第 {updated.get('round_number', 1)} 轮 · 待发言：{updated.get('next_speaker') or '-'}",
                ],
            )
        if op == "handoff_list":
            q = {"project": cmd["project"]} if cmd.get("project") else {}
            path = "/api/handoffs" + ("?" + urlencode(q) if q else "")
            items = self.relay.call(path).get("handoffs", [])
            active = [h for h in items if h.get("status") in {"open", "taken"}]
            if not active:
                suffix = f"（项目 {public_summary(cmd['project'])}）" if cmd.get("project") else ""
                return render_command_card("Avalon 结构化交接", [f"当前没有进行中的结构化交接单{suffix}。"])
            lines = []
            for h in active[:10]:
                pending = sum(1 for r in h.get("context_requests", []) if r.get("status") == "pending")
                req_note = f" · 待裁量补充：{pending}" if pending else ""
                lines.append(
                    f"[{h['id'][:8]}] {public_summary(h['project'])} · {h['from_actor']} -> {h['to_actor']}（{h['status']}）{req_note}\n"
                    f"目标：{public_summary(h['goal'])}"
                )
            return render_command_card(f"Avalon 活跃交接单（{len(active)}）", lines)
        raise ValueError("未知的飞书指令")

    def sync_one(self, row):
        mid = row["mid"]
        if (
            row["owner"] != self.cfg.owner_open_id
            or row["chat"] not in self.cfg.chat_ids
            or row["scope"] != self.cfg.scope
        ):
            self.update(mid, closed=1, last_error="绑定或项目范围已撤销")
            return
        cmd_obj = json.loads(row["cmd"]) if row["cmd"] else None
        if cmd_obj and "command" in cmd_obj and not row["reason"]:
            if row["initial"] is not None:
                card = json.loads(row["initial"])
            else:
                try:
                    card = self.execute_owner_command(row, cmd_obj)
                except (RemoteError, Fault) as exc:
                    if exc.status not in {400, 403, 404, 409}:
                        raise
                    self.update(mid, reason=f"中继拒绝本次指令（HTTP {exc.status}），请核对参数与权限。")
                    row = self.row(mid)
                    card = render(row)
            if self._deliver_card(row, card):
                self.update(mid, closed=1)
            return
        if not row["task"] and not row["reason"]:
            try:
                row = self.dispatch(row)
            except (RemoteError, Fault) as exc:
                if exc.status not in {400, 403, 404, 409}:
                    raise
                self.update(mid, reason=f"中继拒绝本次派单（HTTP {exc.status}），请核对成员、范围和命令。")
                row = self.row(mid)
        root_task, task, messages = None, None, []
        if row["task"]:
            thread = self.relay.call("/api/threads/" + row["thread"])
            root_task = next(t for t in thread["tasks"] if t["id"] == row["task"])
            task = root_task
            if root_task["status"] == "waiting_peer":
                active = {"queued", "running", "accepted", "decision", "clarification"}
                task = next(
                    (
                        t
                        for t in thread["tasks"]
                        if t.get("discussion", {}).get("root_id") == row["task"] and t["status"] in active
                    ),
                    root_task,
                )
            messages = thread["messages"]
        card = render(row, root_task, task, messages)
        if not self._deliver_card(row, card):
            return
        row = self.row(mid)
        decision = None
        if task and task["status"] == "decision":
            decision = next(
                (
                    m["id"]
                    for m in reversed(messages)
                    if m.get("task_id") == task["id"] and m["kind"] == "decision"
                ),
                None,
            )
        if row["current_decision"] != decision:
            self.update(
                mid,
                current_decision=decision,
                decision_task=task["id"] if decision else None,
                decision_action=task["action"] if decision else None,
                decision_version=task["version"] if decision else None,
            )
        if row["reason"] or root_task["status"] in {"succeeded", "failed"}:
            self.update(mid, closed=1)

    def sync(self):
        self.flush_clicks()
        with self.db() as db:
            rows = db.execute(
                "SELECT * FROM ingress WHERE closed=0 AND retry_at<=? ORDER BY rowid", (self.clock(),)
            ).fetchall()
        for row in rows:
            try:
                self.sync_one(row)
            except (Fault, RemoteError, RuntimeError, OSError, StopIteration) as exc:
                # Never log SDK exceptions or content. Retry unrelated tasks independently.
                self.update(
                    row["mid"], last_error=f"等待重试（{type(exc).__name__}）", retry_at=self.clock() + 10
                )

    def decide(self, packet):
        header, event = packet.get("header", {}), packet.get("event", {})
        ctx = event.get("context") or {}
        value = (event.get("action") or {}).get("value") or {}
        if (
            header.get("app_id") != self.cfg.app_id
            or (event.get("operator") or {}).get("open_id") != self.cfg.owner_open_id
            or ctx.get("open_chat_id") not in self.cfg.chat_ids
        ):
            return False, "当前身份或会话无权审批"
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM ingress WHERE card=? AND chat=? AND owner=? AND scope=?",
                (
                    ctx.get("open_message_id"),
                    ctx.get("open_chat_id"),
                    self.cfg.owner_open_id,
                    self.cfg.scope,
                ),
            ).fetchone()
        if (
            not row
            or not isinstance(value, dict)
            or value.get("task") != row["decision_task"]
            or type(value.get("approve")) is not bool
        ):
            return False, "卡片与任务不匹配"
        if (
            not row["current_decision"]
            or value.get("decision") != row["current_decision"]
            or value.get("action") != row["decision_action"]
            or value.get("version") != row["decision_version"]
        ):
            return False, "审批卡已过期或参数无效"
        with self.db() as db:
            db.execute(
                "INSERT OR IGNORE INTO clicks VALUES(?,?,?,?,?,?,?)",
                (
                    value["decision"],
                    row["mid"],
                    value["task"],
                    value["action"],
                    value["version"],
                    value["approve"],
                    "pending",
                ),
            )
            click = db.execute("SELECT * FROM clicks WHERE decision=?", (value["decision"],)).fetchone()
        if (click["action"], click["version"], click["approve"]) != (
            value["action"],
            value["version"],
            value["approve"],
        ):
            return False, "这次决定已提交，请以卡片结果为准"
        return True, "已收下决定，处理结果将更新在原卡片"

    def flush_clicks(self):
        with self.db() as db:
            clicks = db.execute("SELECT * FROM clicks WHERE state='pending'").fetchall()
        for click in clicks:
            row = self.row(click["mid"])
            if row is None:
                with self.db() as db:
                    db.execute("UPDATE clicks SET state='rejected' WHERE decision=?", (click["decision"],))
                continue
            state = "rejected"
            try:
                if (
                    row["owner"] == self.cfg.owner_open_id
                    and row["chat"] in self.cfg.chat_ids
                    and row["scope"] == self.cfg.scope
                ):
                    self.relay.call(
                        "/api/tasks/" + click["task"] + "/decision",
                        {
                            "action": click["action"],
                            "version": click["version"],
                            "approve": bool(click["approve"]),
                            "decision_id": click["decision"],
                            "key": "feishu-decision-" + digest(click["decision"]),
                        },
                    )
                    state = "applied"
            except (RemoteError, Fault) as exc:
                if exc.status not in {400, 403, 404, 409}:
                    continue
            with self.db() as db:
                db.execute("UPDATE clicks SET state=? WHERE decision=?", (state, click["decision"]))
                if state == "rejected":
                    db.execute(
                        "UPDATE ingress SET last_error=? WHERE mid=?",
                        ("中继未接受此次决定，请核对最新审批卡", row["mid"]),
                    )

    def trace(self, value):
        with self.db() as db:
            rows = db.execute(
                "SELECT mid,root,topic,thread,task,card,at,touched,reason,last_error FROM ingress "
                "WHERE mid=? OR thread=? OR task=? OR card=? ORDER BY rowid",
                (value,) * 4,
            ).fetchall()
        result = []
        for row in rows:
            out = dict(row)
            if row["task"]:
                try:
                    tasks = self.relay.call("/api/threads/" + row["thread"])["tasks"]
                    task = next(t for t in tasks if t["id"] == row["task"])
                    out.update(
                        {k: task.get(k) for k in ("status", "enqueued_at", "claimed_at", "finished_at")}
                    )
                except (RemoteError, StopIteration):
                    out["relay"] = "中继当前不可读"
            result.append(out)
        return result


class FeishuTransport:
    def __init__(self, config):
        import lark_oapi as lark

        self.client = (
            lark.Client.builder()
            .app_id(config.app_id)
            .app_secret(config.app_secret)
            .timeout(7)
            .log_level(lark.LogLevel.ERROR)
            .build()
        )

    def reply(self, mid, card, key):
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        body = (
            ReplyMessageRequestBody.builder()
            .msg_type("interactive")
            .reply_in_thread(True)
            .uuid(key)
            .content(card)
            .build()
        )
        req = ReplyMessageRequest.builder().message_id(mid).request_body(body).build()
        response = self.client.im.v1.message.reply(req)
        if not response.success() or not getattr(response.data, "message_id", None):
            raise RuntimeError("飞书未返回可核对的回帖 ID")
        return response.data.message_id

    def patch(self, mid, card):
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        body = PatchMessageRequestBody.builder().content(card).build()
        req = PatchMessageRequest.builder().message_id(mid).request_body(body).build()
        if not self.client.im.v1.message.patch(req).success():
            raise RuntimeError("飞书未确认卡片更新")


def event_handler(bridge):
    import lark_oapi as lark
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

    def receive(data):
        bridge.receive(json.loads(lark.JSON.marshal(data)))

    def decide(data):
        ok, msg = bridge.decide(json.loads(lark.JSON.marshal(data)))
        return P2CardActionTriggerResponse({"toast": {"type": "info" if ok else "error", "content": msg}})

    return (
        lark.EventDispatcherHandler.builder("", "", lark.LogLevel.ERROR)
        .register_p2_im_message_receive_v1(receive)
        .register_p2_card_action_trigger(decide)
        .build()
    )


def configure(path):
    if path.exists():
        raise ValueError("配置文件已存在，请直接编辑或选择新文件")
    cfg = Config(
        app_id=input("专用应用 App ID（不要填 Hermes 的应用）: ").strip(),
        app_secret=getpass("专用应用 App Secret（隐藏输入）: ").strip(),
        owner_open_id=input("经核实的机主 open_id: ").strip(),
        chat_ids=input("允许回传的 chat_id（空格分隔）: ").split(),
        scope=input("RelayDesk 项目范围 [demo]: ").strip() or "demo",
        hint=input("接单机器使用的项目别名 [relay-sample]: ").strip() or "relay-sample",
        target=input("默认接单身份 [backend]: ").strip() or "backend",
    ).validate()
    ensure_private_dir(path.parent, parents=True, exist_ok=True, protect_acl=True)
    admin.create_once(path, json.dumps(vars(cfg), ensure_ascii=False, indent=2) + "\n")
    print("已保存本机私有配置。")


@contextmanager
def single_consumer(app_id):
    if os.name != "posix":
        base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "Avalon" / "feishu-locks"
        ensure_private_dir(base, parents=True, exist_ok=True, protect_acl=True)
        lock_db = base / f"{digest(app_id)}.lock.sqlite"
        try:
            with owner_file(lock_db):
                yield
        except OwnerBusy as exc:
            raise ValueError("本机已有此应用的飞书接收进程") from exc
        return

    import fcntl

    cache = Path(tempfile.gettempdir()) / f"relaydesk-feishu-{os.getuid()}"
    cache.mkdir(mode=0o700, exist_ok=True)
    meta = cache.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
        raise ValueError("本机飞书应用锁目录不属于当前用户或权限无效")
    with (cache / digest(app_id)).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("本机已有此应用的飞书接收进程") from exc
        yield


def run(args, cfg):
    import logging

    if args.check:
        FeishuTransport(cfg)
        event_handler(None)
        print("飞书配置和 SDK 接口已通过本地检查。租户权限与真实收发须用实际消息验证。")
        return
    relay = Client(
        f"http://127.0.0.1:{args.relay_port if args.relay_port is not None else cfg.relay_port}",
        (args.state / "tokens" / installation_owner(args.state)).read_text(encoding="utf-8-sig").strip(),
    )
    if args.trace:
        bridge = Bridge(args.state, cfg, relay, None)
        print(json.dumps(bridge.trace(args.trace), ensure_ascii=False, indent=2))
        return
    import lark_oapi as lark

    # SDK connection errors can contain a signed WebSocket URL. Emit only local fixed messages.
    logging.getLogger("Lark").disabled = True
    with single_consumer(cfg.app_id):
        bridge = Bridge(args.state, cfg, relay, FeishuTransport(cfg))
        stop = threading.Event()

        def pump():
            while not stop.is_set():
                try:
                    bridge.sync()
                except Exception as exc:
                    print(f"飞书同步暂停后将重试（{type(exc).__name__}）", file=sys.stderr, flush=True)
                stop.wait(2)

        threading.Thread(target=pump, daemon=True).start()
        try:
            lark.ws.Client(
                cfg.app_id,
                cfg.app_secret,
                event_handler=event_handler(bridge),
                log_level=lark.LogLevel.ERROR,
            ).start()
        except Exception as exc:
            raise ValueError(f"飞书连接已中断（{type(exc).__name__}）") from None
        finally:
            stop.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    parser.add_argument("--relay-port", type=int, help="覆盖本机中继端口")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--configure", action="store_true")
    group.add_argument("--check", action="store_true")
    group.add_argument("--trace", metavar="MESSAGE_OR_THREAD_OR_TASK_ID")
    args = parser.parse_args()
    if args.relay_port is not None and not 0 < args.relay_port <= 65535:
        parser.error("本机中继端口须在 1 到 65535 之间")
    if os.name != "nt":
        os.umask(0o077)
    try:
        if args.configure:
            configure(args.config)
        else:
            run(args, Config.load(args.config))
    except ImportError as exc:
        parser.exit(2, f"缺少专用运行依赖 {exc.name}，请安装 requirements-feishu.txt。\n")
    except (OSError, ValueError, TypeError) as exc:
        # JSON parser errors may quote attacker-controlled text; keep credentials out of logs.
        parser.exit(2, f"飞书配置或运行状态无效（{type(exc).__name__}）。请核对 docs/feishu.md。\n")


if __name__ == "__main__":
    main()
