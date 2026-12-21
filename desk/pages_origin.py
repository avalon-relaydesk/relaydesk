"""Return one authenticated private Pages reply to the originating desktop Codex thread.

The operator supplies native connector results over stdin, never copied page text.
No sign-in, remote write, thread creation, notification or background model call.
"""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import stat
import sys
import uuid

from . import cloud_pages as proof, cloud_worker as worker, pages_bridge as bridge
from .cloud_actor import Mailbox, canonical_id, plain
from .pair_client import private_directory


SCHEMA = """
CREATE TABLE IF NOT EXISTS pages_origin(
    label TEXT PRIMARY KEY, actor TEXT NOT NULL, task TEXT UNIQUE NOT NULL, host TEXT NOT NULL,
    session TEXT NOT NULL, journal TEXT NOT NULL, target TEXT NOT NULL, marker TEXT UNIQUE NOT NULL,
    recovered INTEGER NOT NULL, request TEXT NOT NULL, registered TEXT NOT NULL,
    nonce TEXT, start_offset INTEGER, opened TEXT, received TEXT
);
"""


def desktop():
    """Only the active, existing desktop session in its own project may collect."""
    sid = canonical_id(os.environ.get("CODEX_THREAD_ID"))
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
    paths = list((home / "sessions").glob("*/*/*/rollout-*-" + sid + ".jsonl"))
    if len(paths) != 1:
        raise ValueError("无法唯一核实桌面原会话")
    path, = paths
    plain(path, stat.S_ISREG)
    with path.open("rb") as f:
        header = json.loads(f.readline(1024 * 1024))
    meta = header["payload"]
    if (header["type"] != "session_meta" or meta["id"] != sid
            or not os.path.isabs(meta["cwd"]) or not os.path.samefile(meta["cwd"], Path.cwd())):
        raise ValueError("原会话工作区不符")
    device = [proof.ident(socket.gethostname()), str(home), str(Path.cwd().resolve())]
    host = proof.digest(json.dumps(device, ensure_ascii=False))
    return host, sid, path


class Capture:
    """Adapter for direct, structured results from the three authenticated read tools."""
    def __init__(self, data):
        self.data = data

    def call(self, name, args):
        result = self.data[name]
        if not isinstance(result, dict) or "error" in result or result.get("isError"):
            raise ValueError("连接器读取失败")
        return result


def observe(data, target):
    api = Capture(data)
    bridge.owner_only(api, target)
    return bridge.snapshot(api, target)


def route(db, box, label, origin):
    host, sid, path = origin
    row = db.execute("SELECT * FROM pages_origin WHERE label=?", (label,)).fetchone()
    if row and (row["actor"], row["host"], row["session"], row["journal"]) != (
            box.actor, host, sid, proof.digest(str(path))):
        raise ValueError("禁止跨设备、邮箱或会话收件")
    return row


def question(row):
    return bridge.question_body(json.loads(row["request"]), row["marker"])


def start(db, box, label, origin, data, recover):
    target = [proof.ident(data[k]) for k in ("page", "block", "owner")]
    source = observe(data, target)
    host, sid, path = origin
    prompt = data["prompt"]
    if not isinstance(prompt, str) or label not in prompt or any(
            len(v) >= 8 and v in prompt for v in target + [sid]):
        raise ValueError("需给出带单号、无私人标识的任务")
    marker = data["marker"] if recover else secrets.token_hex(16)
    if not re.fullmatch("[a-f0-9]{32}", marker):
        raise ValueError("无效留言号")
    request = dict(v=1, actor=box.actor, task=str(uuid.uuid4()), thread=sid,
                   challenge=secrets.token_urlsafe(32), prompt=prompt, stage="direct",
                   expires_at=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat())
    worker.validate_request(request, box.actor)
    body = bridge.question_body(request, marker)
    if recover:
        ref = checked_anchor(source, target, body, sid)
        if not ref or (ref["comment"], ref["anchor"]) != (data["comment"], data["anchor"]):
            raise ValueError("无法核实待补绑的原留言")
    elif len(source["threads"]) >= 100 or any(
            label in m.get("body", "") for t in source["threads"] for m in t["messages"]):
        raise ValueError("已出现相同单号或收件区已满")
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = route(db, box, label, origin)
        if row:
            if (json.loads(row["target"]) != target or json.loads(row["request"])["prompt"] != prompt
                    or row["recovered"] != recover or (recover and row["marker"] != marker)):
                raise ValueError("单号已有其他绑定")
        else:
            db.execute("""INSERT INTO pages_origin(label,actor,task,host,session,journal,target,marker,
                       recovered,request,registered) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                       (label, box.actor, request["task"], host, sid, proof.digest(str(path)),
                        json.dumps(target), marker, int(recover), worker.encode(request), proof.stamp()))
    row = route(db, box, label, origin)
    request = json.loads(row["request"])
    worker.publish_once(box.requests / (row["task"] + ".json"), request)
    if box.request(row["task"]) != request:
        raise ValueError("交接请求已变化")
    out = bridge.reserve(db, box, request, target, marker=row["marker"])
    if out["marker"] != row["marker"]:
        raise ValueError("出站留言号不符")
    with db:
        first = db.execute("UPDATE pages_outbox SET attempted=1 WHERE actor=? AND task=? AND attempted=0",
                           (box.actor, row["task"])).rowcount
    if recover:
        return collect(db, box, row, data)
    if not first:
        return {"status": "check-existing"}
    return {"status": "post-once", "body": question(row)}


def checked_anchor(source, target, body, sid):
    ref = bridge.anchor(source, target, body)
    if ref:
        first, _ = proof.messages_for(source, ref)
        if (first.get("authorType"), first.get("agent_kind"), first.get("conversation_id")) != (
                "agent", "chatgpt", sid):
            raise ValueError("原留言并非这个 Codex 会话发出")
    return ref


def collect(db, box, row, data):
    target, task = json.loads(row["target"]), row["task"]
    source = observe(data, target)
    ref = checked_anchor(source, target, question(row), row["session"])
    ticket = db.execute("SELECT * FROM pages_ticket WHERE task=? AND actor=?", (task, box.actor)).fetchone()
    if not ref:
        if ticket:
            raise ValueError("原留言已变化或消失")
        return {"status": "awaiting-publication-confirmation"}
    if not ticket:
        if box.request(task) != json.loads(row["request"]):
            raise ValueError("交接请求已变化")
        proof.bind(db, box, task, ref, source)
    ticket = proof.ticket(db, box, task)
    first, replies = proof.bound_messages(source, ticket)
    if (ref["comment"], ref["anchor"]) != (ticket["comment"], ticket["anchor"]):
        raise ValueError("原评论绑定不符")
    pin = proof.source_pin(db, ticket)
    if not pin:
        if not data.get("message"):
            return {"status": "source-review-required"}
        result = proof.review_source(db, box, task, source, data["message"], data.get("confirmed_review"))
        if result["status"] == "candidate":
            return result
        pin = proof.source_pin(db, ticket)
    # Require one unambiguous native answer, even on the first reviewed ticket.
    matches = [m for m in replies if m.get("authorType") == "agent" and proof.author(m) == ticket["owner"]
               and m.get("agent_kind") == pin["kind"] and m.get("conversation_id") == pin["conversation"]]
    if len(matches) > 1 or (matches and not matches[0].get("body", "").startswith(row["label"] + "｜")):
        raise ValueError("原生回复重复或单号不符")
    outcome = proof.deliver(db, box, task, source)
    return status(db, box, row) | {"mailbox": outcome["status"]}


def status(db, box, row):
    ticket = db.execute("SELECT bound_at,created,delivered_at,reply_hash FROM pages_ticket WHERE actor=? AND task=?",
                        (box.actor, row["task"])).fetchone()
    state = "awaiting-publication-confirmation"
    if ticket:
        state = "bound"
        if ticket["delivered_at"]:
            state = "mailbox-received"
        if row["opened"]:
            state = "awaiting-transcript"
        if row["received"]:
            state = "origin-received"
    return {"status": state, "key": row["label"], "recovered": bool(row["recovered"]),
            "registered": row["registered"], **(dict(ticket) if ticket else {}),
            "opened": row["opened"], "received": row["received"]}


def envelope(db, box, row):
    ticket = proof.ticket(db, box, row["task"])
    request = json.loads(row["request"])
    if (not ticket["delivered_at"] or ticket["thread"] != row["session"]
            or proof.request_hash(request) != ticket["request_hash"]):
        raise ValueError("交接单未收到可核验正文")
    answer = worker.load_message(box.replies / (row["task"] + ".json"))
    # Expiry limits new submissions, not reading an answer already accepted on time.
    text = worker.validate_reply(answer, request, now=datetime.fromisoformat(row["registered"]).timestamp())
    if proof.digest(text) != ticket["reply_hash"]:
        raise ValueError("正文与原始回信摘要不符")
    return {"type": "relaydesk.pages.reply", "key": row["label"], "receipt": row["nonce"],
            "sha256": ticket["reply_hash"], "body": text}


def evidence(path, row, expected):
    """Read only records appended after this pull. A notice or a quoted prompt is not proof."""
    with path.open("rb") as f:
        f.seek(row["start_offset"])
        for line in f:
            if row["nonce"].encode("ascii") not in line or not line.endswith(b"\n"):
                continue
            record = json.loads(line)
            payload = record.get("payload", {})
            if (record.get("type") != "response_item" or not payload.get("call_id")
                    or payload.get("type") not in ("custom_tool_call_output", "function_call_output")):
                continue
            out = payload.get("output")
            if isinstance(out, str):
                out = [{"type": "input_text", "text": out}]
            if not isinstance(out, list):
                continue
            for item in out:
                if not isinstance(item, dict) or item.get("type") not in ("input_text", "text"):
                    continue
                try:
                    value = json.loads(item["text"], object_pairs_hook=worker.strict_object)
                except (ValueError, TypeError, KeyError):
                    continue
                if value == expected:
                    seen = proof.created({"createdAt": record["timestamp"]})
                    if seen >= datetime.fromisoformat(row["opened"]):
                        return seen.astimezone(timezone.utc).isoformat()
    return None


def receive(db, box, label, origin, action):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = route(db, box, label, origin)
        if not row:
            raise ValueError("未找到已登记的原会话")
        if action == "status" or row["received"]:
            return status(db, box, row)
        if action == "read" and not row["nonce"]:
            db.execute("UPDATE pages_origin SET nonce=?,start_offset=?,opened=? WHERE label=?",
                       (secrets.token_hex(16), origin[2].stat().st_size, proof.stamp(), label))
            row = route(db, box, label, origin)
        value = envelope(db, box, row)
        if action == "read":
            return value
        if not row["nonce"]:
            raise ValueError("请先在原会话读取正文")
        seen = evidence(origin[2], row, value)
        if seen:
            db.execute("UPDATE pages_origin SET received=? WHERE label=?", (seen, label))
        return status(db, box, route(db, box, label, origin))


def run(root, actor, label, action, data):
    bridge.require_experimental_bridge()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,79}", label):
        raise ValueError("无效交接单号")
    origin = desktop()
    private_directory(root)
    folder = root / "mailbox"
    if action in ("prepare", "recover"):
        worker.prepare_mailbox(folder, actor)
    box = Mailbox(folder, actor)
    with closing(proof.journal(root / "proof", box)) as db:
        bridge.setup(db)
        db.executescript(SCHEMA)
        if action in ("prepare", "recover"):
            return start(db, box, label, origin, data, action == "recover")
        if action == "collect":
            row = route(db, box, label, origin)
            if not row:
                raise ValueError("单号未登记")
            return collect(db, box, row, data)
        return receive(db, box, label, origin, action)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("action", choices=["prepare", "recover", "collect", "status", "read", "ack"])
    args = parser.parse_args()
    try:
        data = {}
        if args.action in ("prepare", "recover", "collect"):
            raw = sys.stdin.buffer.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError("连接器数据过大")
            data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=worker.strict_object)
        result = run(args.state, args.actor, args.key, args.action, data)
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError, sqlite3.Error):
        parser.exit(2, "未通过原会话、来源或私有记录核验，请检查授权、绑定和结构化回执。请勿重发。\n")


if __name__ == "__main__":
    main()
