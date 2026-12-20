"""Outbound development worker with a read-only fixture adapter and a durable journal."""

import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import ipaddress
import json
import logging
import os
from pathlib import Path
import random
import re
import secrets
import signal
import sqlite3
import ssl
import threading
import time
from urllib import error, parse, request
import uuid

from .fs_compat import ensure_private_dir, terminate_process_tree
from .public_text import PRIVATE_MATERIAL
from .sqlite_compat import configure_connection

_CURRENT_HEARTBEAT = threading.local()


def register_active_subprocess(proc) -> None:
    """Register a running child process with the current thread's Heartbeat for immediate cancel termination."""
    hb = getattr(_CURRENT_HEARTBEAT, "current", None)
    if hb is not None and hasattr(hb, "register_process"):
        hb.register_process(proc)


def unregister_active_subprocess(proc) -> None:
    """Unregister a finished child process from the current thread's Heartbeat."""
    hb = getattr(_CURRENT_HEARTBEAT, "current", None)
    if hb is not None and hasattr(hb, "unregister_process"):
        hb.unregister_process(proc)


LOG = logging.getLogger("relaydesk.worker")
ADAPTERS = {"fixture": "离线演示（测试清单）", "codex": "本机 Codex", "hermes": "个人 Hermes",
            "antigravity": "本机 Antigravity (agy)",
            "claude": "本机 Claude Code",
            "openai_compat": "本机 OpenAI 兼容模型网关 (BYOK)",
            "magpie": "本机 OpenAI 兼容模型网关（兼容别名）",
            "windows-check": "Windows 联调（本机版本核验与 Codex 续接检查）"}
VERSION_GOALS = {"读取测试项目版本", "读取示例项目版本", "查询测试项目版本", "read project version"}
VERSION_CONTEXTS = {"", "只读版本核验", "只读测试", "本地测试", "read-only version check"}
VERSION_CHECKS = {"返回版本及校验摘要", "返回版本和校验摘要", "返回版本", "return version and checksum"}
BOUNDED_TASK_PREFIXES = ("roundtable-", "saber-", "readonly-v2")
FIXTURE = "relay-fixture.json"


class RemoteError(Exception):
    """Never include credential-bearing request contents or arbitrary raw secrets."""
    def __init__(self, message, status=None, *, detail=None, body=None):
        super().__init__(message)
        self.status = status
        self.detail = detail
        self.body = body


def _sanitize_remote_error_body(raw_bytes):
    if not raw_bytes:
        return None, None
    try:
        text = raw_bytes.decode("utf-8", errors="replace").strip()
    except Exception:
        return None, None
    if not text:
        return None, None
    parsed = None
    detail = None
    try:
        obj = json.loads(text)
    except ValueError:
        obj = None
    if isinstance(obj, dict):
        raw_err = obj.get("error")
        if isinstance(raw_err, dict):
            raw_err = raw_err.get("message") or raw_err.get("detail")
        if not isinstance(raw_err, str):
            raw_err = obj.get("detail") if isinstance(obj.get("detail"), str) else obj.get("message")
        if isinstance(raw_err, str) and raw_err.strip():
            detail = " ".join(PRIVATE_MATERIAL.sub("[已隐藏]", raw_err).split())[:300]
            parsed = {"error": detail}
            if isinstance(obj.get("code"), (str, int)) and not isinstance(obj.get("code"), bool):
                parsed["code"] = obj["code"]
            if isinstance(obj.get("status"), str) and len(obj["status"]) <= 64:
                parsed["status"] = obj["status"]
    return detail, parsed


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RemoteError("中继返回重定向，请配置最终服务地址。")


class Client:
    DEFAULT_MAX_BYTES = 8 * 1024 * 1024

    def __init__(self, url, token, ca_file=None):
        parts = parse.urlsplit(url)
        if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("中继 URL 格式无效。")
        try:
            local = ipaddress.ip_address(parts.hostname).is_loopback
        except ValueError:
            local = parts.hostname == "localhost"
        if parts.scheme != "https" and not (local and parts.scheme == "http"):
            raise ValueError("远程中继需要 HTTPS；本地或隧道可使用回环 HTTP。")
        self.url = url.rstrip("/")
        self.token = token
        handlers = [NoRedirect()]
        if ca_file is not None:
            if parts.scheme != "https":
                raise ValueError("指定专用 CA 时必须使用 HTTPS。")
            # Explicit CA and direct sockets for this home-LAN connection only.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cafile=ca_file)
            handlers += [request.ProxyHandler({}), request.HTTPSHandler(context=context)]
        self.opener = request.build_opener(*handlers)

    @staticmethod
    def _validate_route(route):
        if not isinstance(route, str) or not route.startswith("/"):
            raise ValueError("无效的中继请求路径")
        if any(ch in route for ch in ("\r", "\n", "\x00", "#")):
            raise ValueError("无效的中继请求路径")
        path_only = route.split("?", 1)[0]
        if "\\" in path_only or ".." in path_only.split("/"):
            raise ValueError("无效的中继请求路径")
        return route

    def call(self, route, data=None, *, timeout=10.0, max_bytes=DEFAULT_MAX_BYTES):
        safe_route = self._validate_route(route)
        eff_timeout = max(0.5, float(timeout))
        eff_limit = max(1024, int(max_bytes))
        payload = None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
        req = request.Request(self.url + safe_route, data=payload, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json",
        })
        try:
            with self.opener.open(req, timeout=eff_timeout) as res:
                raw = res.read(eff_limit + 1)
                if len(raw) > eff_limit:
                    raise RemoteError("中继响应体超过安全上限")
                return json.loads(raw.decode("utf-8"))
        except error.HTTPError as exc:
            try:
                raw_err = exc.read(4096)
            except OSError:
                raw_err = b""
            finally:
                exc.close()
            detail, safe_body = _sanitize_remote_error_body(raw_err)
            msg = f"中继返回 HTTP {exc.code}：{detail}" if detail else f"中继返回 HTTP {exc.code}"
            raise RemoteError(msg, exc.code, detail=detail, body=safe_body) from exc
        except error.URLError as exc:
            if isinstance(exc.reason, ssl.SSLCertVerificationError):
                raise RemoteError("TLS 证书校验失败，请核对私有 CA、URL 地址和本机时间") from exc
            if isinstance(exc.reason, ConnectionRefusedError):
                raise RemoteError("中继拒绝连接，请核对监听地址与端口") from exc
            if isinstance(exc.reason, TimeoutError):
                raise RemoteError(f"中继请求超时（>{eff_timeout:.0f}s）") from exc
            raise RemoteError("中继连接失败，请核对局域网路由、代理和防火墙") from exc
        except TimeoutError as exc:
            raise RemoteError(f"中继请求超时（>{eff_timeout:.0f}s）") from exc
        except (HTTPException, OSError, ValueError) as exc:
            raise RemoteError("中继响应中断或无效") from exc


@dataclass(frozen=True)
class Project:
    scope: str
    alias: str
    hints: tuple
    path: Path
    session: str | None
    codex_session: str | None
    baseline: str | None = None
    magpie_record: str | None = None
    discussion_files: tuple = ()
    magpie_model: str | None = None
    openai_compat_model: str | None = None
    openai_compat_url: str | None = None


class Catalog:
    def __init__(self, filename):
        file = Path(filename)
        raw = json.loads(file.read_text(encoding="utf-8-sig"))
        self.projects = []
        for item in raw["projects"]:
            alias = item["alias"]
            hints = item.get("hints", [])
            if not isinstance(hints, list) or any(
                not isinstance(v, str) or not v.strip() or len(v) > 100
                or any(c in v for c in "/\\:\r\n") for v in [alias, *hints]
            ):
                raise ValueError("项目别名和可公开线索必须是短名称。")
            shared = item.get("discussion_files", [])
            if not isinstance(shared, list) or len(shared) > 16 or any(
                    not isinstance(v, str) or not v or Path(v).is_absolute() or ".." in Path(v).parts for v in shared):
                raise ValueError("discussion_files 应为最多 16 个项目内相对文件名")
            legacy_model = item.get("magpie_model")
            if legacy_model is not None and (not isinstance(legacy_model, str) or not 0 < len(legacy_model) <= 250):
                raise ValueError("magpie_model 应为网关中已有的模型名称")
            compat_model = item.get("openai_compat_model")
            if compat_model is not None and (not isinstance(compat_model, str) or not 0 < len(compat_model) <= 250):
                raise ValueError("openai_compat_model 应为网关中已有的模型名称")
            compat_url = item.get("openai_compat_url")
            if compat_url is not None and (
                not isinstance(compat_url, str) or not 0 < len(compat_url.strip()) <= 500
                or any(c in compat_url for c in "\r\n\x00")
            ):
                raise ValueError("openai_compat_url 应为有效的 OpenAI 兼容网关地址")
            self.projects.append(Project(item["scope"], alias, tuple(hints),
                                         (file.parent / item["path"]).resolve(), item.get("session"),
                                         item.get("codex_session"), raw.get("baseline"),
                                         item.get("magpie_record"), tuple(shared), legacy_model,
                                         compat_model, compat_url.strip() if isinstance(compat_url, str) else None))

    def resolve(self, scope, hint):
        eligible = [p for p in self.projects if p.scope == scope]
        needle = hint.strip().casefold()
        matches = [p for p in eligible if not needle or any(
            x.casefold() == needle for x in (p.alias, *p.hints))]
        if len(matches) == 1:
            return matches[0], ""
        choices = "；".join(" / ".join((p.alias, *p.hints)) for p in matches or eligible)
        if not eligible:
            return None, "本机没有该项目范围的授权目录，请发起者核对范围或联系本机维护者。"
        issue = "线索匹配到多个仓库" if matches else "线索未匹配本地仓库"
        return None, f"{issue}。请发起者补充唯一项目线索。可用名称：{choices}"


class Journal:
    def __init__(self, path, agent, endpoint):
        path = Path(path)
        ensure_private_dir(path.parent, parents=True, exist_ok=True)
        # The journal contains machine-local directories and underlying session IDs.
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        self.lock_path = str(path) + ".lock"
        self.db = sqlite3.connect(path)
        try:
            self.db.row_factory = sqlite3.Row
            # Keep worker journals in rollback (DELETE) mode so foreground_mailbox read-only checks never see WAL.
            configure_connection(self.db, path, timeout_ms=10000, set_journal=False)
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK(id=1), agent, endpoint);
                CREATE TABLE IF NOT EXISTS owner_instance (
                    id INTEGER PRIMARY KEY CHECK(id=1), instance TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, project TEXT NOT NULL, thread_id TEXT NOT NULL,
                    adapter TEXT NOT NULL, provider_id TEXT);
                CREATE INDEX IF NOT EXISTS by_thread ON sessions(scope,project,thread_id);
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, project TEXT NOT NULL, alias TEXT NOT NULL,
                    session TEXT NOT NULL, mode TEXT NOT NULL, phase TEXT NOT NULL, event TEXT);
                CREATE TABLE IF NOT EXISTS native_checks (
                    task_id TEXT PRIMARY KEY, candidate TEXT, returned TEXT);
                CREATE TABLE IF NOT EXISTS native_turn_proofs (
                    task_id TEXT PRIMARY KEY, marker TEXT NOT NULL, version TEXT NOT NULL, baseline TEXT,
                    verified_turn TEXT, blocker TEXT);
                CREATE TABLE IF NOT EXISTS turns (
                    task_id TEXT PRIMARY KEY, session TEXT NOT NULL, event TEXT NOT NULL);
            """)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO identity VALUES(1,?,?)", (agent, endpoint))
                bound = self.db.execute("SELECT agent,endpoint FROM identity").fetchone()
            if tuple(bound) != (agent, endpoint):
                raise ValueError("工作日志属于另一身份或中继，请选择对应日志。")
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO owner_instance VALUES(1,?)", (str(uuid.uuid4()),))
                self.instance = self.db.execute("SELECT instance FROM owner_instance WHERE id=1").fetchone()[0]
        except BaseException:
            self.db.close()
            raise

    def close(self):
        if getattr(self, "db", None) is not None:
            try:
                self.db.close()
            except sqlite3.Error:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    @contextmanager
    def exclusive(self):
        # SQLite releases this separate local coordinator lock on process exit, on Windows too.
        guard = sqlite3.connect(self.lock_path, timeout=0)
        try:
            try:
                guard.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                primary_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if primary_code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                yield False
            else:
                yield True
        finally:
            if guard.in_transaction:
                try:
                    guard.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            guard.close()

    def job(self, tid):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (tid,)).fetchone()

    def plan(self, task, project, adapter):
        with self.db:
            key = (task["scope"], str(project.path), adapter)
            found = None
            if adapter == "fixture" and project.session:
                found = self.db.execute(
                    "SELECT id FROM sessions WHERE scope=? AND project=? AND adapter=? AND id=?", (*key, project.session)
                ).fetchone()
            if not found:
                found = self.db.execute(
                    "SELECT id FROM sessions WHERE scope=? AND project=? AND adapter=? AND thread_id=? "
                    "AND (adapter='fixture' OR provider_id IS NOT NULL) ORDER BY rowid DESC LIMIT 1",
                    (*key, task["thread_id"])).fetchone()
            if found:
                session, mode = found["id"], "resume"
            else:
                session, mode = ("test-" if adapter == "fixture" else "codex-") + uuid.uuid4().hex, "new"
                self.db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,NULL)",
                                (session, task["scope"], str(project.path), task["thread_id"], adapter))
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,'planned',NULL)",
                            (task["id"], task["thread_id"], str(project.path), project.alias, session, mode))
        return self.job(task["id"])

    def executing(self, tid):
        with self.db:
            self.db.execute("UPDATE jobs SET phase='executing' WHERE id=? AND phase='planned'", (tid,))

    def attach(self, tid, event, *, turn=False):
        payload = json.dumps(event, ensure_ascii=False)
        with self.db:
            if turn:
                self.db.execute("INSERT INTO turns SELECT id,session,? FROM jobs WHERE id=?", (payload, tid))
            self.db.execute("UPDATE jobs SET phase='ready',event=? WHERE id=?", (payload, tid))

    def record_unmapped(self, task):
        with self.db:
            self.db.execute("INSERT INTO jobs VALUES(?,?,'','','','','executing',NULL)",
                            (task["id"], task["thread_id"]))

    def mark_sent(self, tid):
        with self.db:
            self.db.execute("UPDATE jobs SET phase='sent' WHERE id=?", (tid,))

    def reconcile(self, client):
        # An ack can vanish after a terminal transition. Such tasks will never be claimed again.
        for row in self.db.execute("SELECT id,thread_id,event FROM jobs WHERE phase='ready'"):
            body = json.loads(row["event"])
            state = body["status"]
            task_id = row["id"].partition("/review/")[0]
            try:
                thread = client.call("/api/threads/" + row["thread_id"])
            except RemoteError as exc:
                if exc.status not in (403, 404):
                    raise
                # Keep the receipt for a future re-claim if access is restored.
                with self.db:
                    self.db.execute("UPDATE jobs SET phase='unverified' WHERE id=?", (row["id"],))
                continue
            if state == "followup":
                delivered = any(m["task_id"] == task_id and m["kind"] == "followup" and
                                m["parent_id"] == body["reply_to"] for m in thread["messages"])
            else:
                delivered = any(t["id"] == task_id and
                                (t["status"] == state or t["status"] in ("succeeded", "failed"))
                                for t in thread["tasks"])
            if delivered:
                self.mark_sent(row["id"])


def event(status, text, details=None):
    body = {"status": status, "text": text, "details": details or {}}
    return body


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def read_manifest(directory):
    path = directory / FIXTURE
    # Only two public fields leave this machine. Local files, absolute paths and logs stay here.
    if path.is_symlink() or not path.is_file():
        raise ValueError("缺少测试版本清单")
    with path.open("rb") as src:
        content = src.read(4097)
    if len(content) > 4096:
        raise ValueError("测试清单过大")
    # Reject extra or repeated fields before handing the same synthetic file to Codex.
    text = content.decode("utf-8-sig")
    pairs = json.loads(text, object_pairs_hook=list)
    if not isinstance(pairs, list) or len(pairs) != 2 or not text.lstrip().startswith("{"):
        raise ValueError("测试清单字段无效")
    manifest = dict(pairs)
    name, version = manifest["name"], manifest["version"]
    if not (re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name) and
            re.fullmatch(r"[A-Za-z0-9_.+-]{1,60}", version)):
        raise ValueError("项目标识或版本无效")
    return name, version


class VersionAdapter:
    def __init__(self, name="fixture"):
        self.name = name

    def codex_turn(self, project, job, version, db):
        from . import codex_reader
        source = db.execute("SELECT * FROM sessions WHERE id=?", (job["session"],)).fetchone()
        candidate = source["provider_id"] or project.codex_session
        previous = None
        options = {}
        if self.name == "windows-check":
            # Preserve the explicit pre-dispatch baseline even when lookup/launch fails.
            marker = secrets.token_hex(16)
            with db:
                db.execute("INSERT INTO native_turn_proofs(task_id,marker,version,baseline) VALUES(?,?,?,?)",
                           (job["id"], marker, version, project.baseline))
            options = {"marker": marker, "require_resume": project.baseline == "magpie"}
            reasons = {
                "magpie_blocked": "Magpie 绑定未通过本机核对，具体准备原因保存在本机目录表",
                "ambiguous": "测试目录存在多个候选，需在本机指定正确的空闲会话",
                "blocked": "准备阶段未能确认原生会话状态，具体准备原因保存在本机目录表",
                "no_idle": "合成项目内没有可确认空闲的原生会话",
            }
            if project.baseline in reasons:
                raise codex_reader.CodexReadError(reasons[project.baseline])
            candidate = project.codex_session
            if project.baseline == "magpie":
                from .magpie_binding import BindingUnavailable, candidate_for
                try:
                    bound = candidate_for(project.path, project.magpie_record)
                except BindingUnavailable as error:
                    raise codex_reader.CodexReadError(str(error)) from error
                if bound != candidate:
                    raise codex_reader.CodexReadError("Magpie 绑定已变更，请先核对当前测试会话")
        if candidate and codex_reader.session_belongs_to(project.path, candidate):
            previous = candidate
        if self.name == "windows-check":
            if project.baseline == "magpie" and not previous:
                raise codex_reader.CodexReadError("已绑定的 Magpie 测试会话无法在本机确认")
            with db:
                db.execute("INSERT INTO native_checks(task_id,candidate) VALUES(?,?)", (job["id"], previous))
        private_id, mode = codex_reader.read_version(project.path, previous, version, **options)
        resumed = mode in ("resume", "resumed")
        session = job["session"]
        if self.name == "windows-check" and project.baseline == "magpie":
            if not resumed or private_id != previous:
                raise codex_reader.CodexReadError("未证实：返回的会话与本机绑定不一致")
            turn = codex_reader.persisted_result_turn(project.path, private_id, version, marker)
            if not turn:
                raise codex_reader.CodexReadError("未证实：原生会话未读到同时匹配本轮标记与结果的已完成回复")
            with db:
                db.execute("UPDATE native_turn_proofs SET verified_turn=? WHERE task_id=?", (turn, job["id"]))
        with db:
            if self.name == "windows-check":
                db.execute("UPDATE native_checks SET returned=? WHERE task_id=?", (private_id, job["id"]))
            if source["provider_id"] and (not resumed or source["provider_id"] != private_id):
                session = "codex-" + uuid.uuid4().hex
                db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?)", (
                    session, source["scope"], source["project"], source["thread_id"], self.name, private_id))
            else:
                db.execute("UPDATE sessions SET provider_id=? WHERE id=?", (private_id, session))
            db.execute("UPDATE jobs SET session=?,mode=? WHERE id=?",
                       (session, "resume" if resumed else "new", job["id"]))
        return session, "resume" if resumed else "new"

    def inspect(self, project, job, db):
        from .codex_reader import CodexOutcomeUnknown, CodexReadError
        name, version = read_manifest(project.path)
        receipt = json.dumps({"name": name, "version": version}, ensure_ascii=False, indent=2) + "\n"
        session, mode = job["session"], job["mode"]
        blockers = "无"
        if self.name in ("claude", "hermes", "openai_compat", "magpie", "antigravity"):
            from .discussion import cli_reply, magpie_reply, openai_compat_reply
            prompt = ("请只输出输入中的版本字符串，不调用工具。输入：" +
                      json.dumps({"name": name, "version": version}, ensure_ascii=False))
            if self.name == "openai_compat":
                reply = openai_compat_reply(
                    project.openai_compat_model or project.magpie_model,
                    prompt,
                    base_url=project.openai_compat_url,
                )
            elif self.name == "magpie":
                reply = magpie_reply(project.magpie_model or project.openai_compat_model, prompt)
            else:
                reply = cli_reply(self.name, prompt)
            if not isinstance(reply, str) or reply.strip() != version:
                raise CodexReadError("模型返回的版本与本机清单不符")
        elif self.name in {"codex", "windows-check"}:
            try:
                session, mode = self.codex_turn(project, job, version, db)
            except (CodexReadError, CodexOutcomeUnknown) as error:
                if self.name != "windows-check":
                    raise
                # A local file receipt remains independently verifiable. An uncertain native
                # turn is never replayed to manufacture a successful continuity result.
                session, mode = "", "unverified"
                blockers = "原生 Codex 核验受阻，本轮原会话执行未证实。" + str(error)
                with db:
                    db.execute("UPDATE native_turn_proofs SET blocker=? WHERE task_id=?", (str(error), job["id"]))
        elif self.name != "fixture":
            raise CodexReadError(f"不支持的版本核验适配器：{self.name}")
        # A resumed fixture session has locally stored turns, not just a reused label.
        previous = db.execute("SELECT COUNT(*) FROM turns WHERE session=?", (session,)).fetchone()[0]
        conclusion = f"{name} 的版本为 {version}。"
        check = "已与接单模型返回的版本交叉核验。" if self.name != "fixture" and session else ""
        if self.name == "windows-check" and project.baseline == "magpie" and session:
            check += "已从同一绑定会话的已完成回合读回本轮标记及版本。"
        return event("succeeded", conclusion, {
            "project": project.alias, "session": session, "session_mode": mode,
            "adapter": ADAPTERS[self.name], "conclusion": conclusion,
            "verification": f"已解析 {FIXTURE} 中的 name 和 version。{check}附件保留这两个字段。该会话此前有 {previous} 次已记录交付。",
            "blockers": blockers, "artifact": "sha256:" + sha256(receipt.encode()),
            "artifact_name": FIXTURE, "artifact_body": receipt,
        })


class Heartbeat:
    def __init__(self, client, task, *, on_cancel=None, watch_cancel=True):
        self.client, self.task = client, task
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.cancelled = threading.Event()
        self._on_cancel = on_cancel
        self._procs_lock = threading.Lock()
        self._active_procs = set()
        self._sse_resp = None
        self._sse_lock = threading.Lock()
        self.thread = threading.Thread(target=self.renew, daemon=True)
        self._watch_cancel = bool(watch_cancel and isinstance(client, Client))
        self._cancel_thread = (
            threading.Thread(target=self._watch_cancel_stream, daemon=True)
            if self._watch_cancel
            else None
        )

    def register_process(self, proc) -> None:
        if proc is None:
            return
        should_kill = False
        with self._procs_lock:
            if self.cancelled.is_set() or self.lost.is_set():
                should_kill = True
            else:
                self._active_procs.add(proc)
        if should_kill:
            terminate_process_tree(proc, force=True)

    def unregister_process(self, proc) -> None:
        if proc is None:
            return
        with self._procs_lock:
            self._active_procs.discard(proc)

    def abort_active_processes(self) -> int:
        with self._procs_lock:
            procs = list(self._active_procs)
            self._active_procs.clear()
        killed = 0
        for proc in procs:
            try:
                if proc.poll() is None:
                    terminate_process_tree(proc, force=True)
                    killed += 1
            except Exception:
                pass
        return killed

    def trigger_cancel(self) -> None:
        already = self.cancelled.is_set()
        self.cancelled.set()
        self.lost.set()
        self.abort_active_processes()
        if not already and callable(self._on_cancel):
            try:
                self._on_cancel(self.task)
            except Exception:
                pass

    def _watch_cancel_stream(self) -> None:
        """Listen to SSE `task.cancelled` / `task.updated` for sub-second abort of running tasks."""
        task_id = str(self.task.get("id") or "")
        if not task_id:
            return
        url = self.client.url + "/api/events/stream?topics=task.cancelled,task.updated"
        req = request.Request(url, headers={
            "Authorization": "Bearer " + self.client.token,
            "Accept": "text/event-stream",
        })
        try:
            resp = self.client.opener.open(req, timeout=2.0)
        except Exception:
            return
        with self._sse_lock:
            if self.stop.is_set():
                try:
                    resp.close()
                except Exception:
                    pass
                return
            self._sse_resp = resp
        try:
            fp = getattr(resp, "fp", None)
            raw_sock = getattr(fp, "raw", None)
            sock = getattr(raw_sock, "_sock", None)
            if sock is not None and hasattr(sock, "settimeout"):
                sock.settimeout(0.5)
            cur_event = ""
            while not self.stop.is_set() and not self.cancelled.is_set():
                try:
                    raw_line = resp.readline()
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    cur_event = ""
                    continue
                if line.startswith("event:"):
                    cur_event = line[6:].strip()
                elif line.startswith("data:"):
                    payload_text = line[5:].strip()
                    try:
                        obj = json.loads(payload_text)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if str(obj.get("task_id") or "") != task_id:
                        continue
                    if cur_event == "task.cancelled" or (
                        cur_event == "task.updated" and str(obj.get("status") or "") == "cancelled"
                    ):
                        self.trigger_cancel()
                        return
        except Exception:
            return
        finally:
            with self._sse_lock:
                self._sse_resp = None
            try:
                resp.close()
            except Exception:
                pass

    def renew(self):
        delay = max(0.05, self.task.get("lease_seconds", 30) / 3)
        consecutive_failures = 0
        while not self.stop.wait(delay):
            if self.cancelled.is_set():
                return
            try:
                self.client.call(f"/api/tasks/{self.task['id']}/renew", {"lease": self.task["lease"]})
                consecutive_failures = 0
            except RemoteError as exc:
                transient = exc.status in (None, 429, 502, 503, 504)
                consecutive_failures += 1
                if exc.status == 409:
                    self.trigger_cancel()
                    return
                if not transient or consecutive_failures >= 3:
                    self.lost.set()
                    self.abort_active_processes()
                    return
                retry_wait = min(0.5, delay / 2) + random.uniform(0.0, 0.05)
                if self.stop.wait(retry_wait):
                    return

    def __enter__(self):
        self.thread.start()
        if self._cancel_thread is not None:
            self._cancel_thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        with self._sse_lock:
            resp = self._sse_resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        self.thread.join(timeout=2.0)
        if self._cancel_thread is not None:
            self._cancel_thread.join(timeout=1.5)


class Worker:
    def __init__(self, client, agent, catalog, journal, adapter=None):
        self.client, self.agent, self.catalog, self.journal = client, agent, catalog, journal
        self.adapter = adapter or VersionAdapter()
        self._active_heartbeat = None

    def send(self, task, body, *, per_lease=False):
        payload = json.dumps(body, sort_keys=True, ensure_ascii=False)
        salt = task["lease"] if per_lease else ""
        key = sha256((self.job_id(task) + salt + payload).encode())
        self.client.call(f"/api/tasks/{task['id']}/events", {**body, "lease": task["lease"], "key": key})

    @staticmethod
    def job_id(task):
        step = task.get("discussion", {})
        if step.get("stage") == "summary" and step.get("round", 1) > 1:
            return f"{task['id']}/review/{step['round']}"
        return task["id"]

    def running(self, task, job):
        if "discussion" in task:
            self.send(task, event("running", ADAPTERS[self.adapter.name] + " 正在处理本轮问答。",
                                  {"project": job["alias"], "adapter": ADAPTERS[self.adapter.name]}), per_lease=True)
            return
        mode = "准备续接本地会话" if job["mode"] == "resume" else "准备新建本地会话"
        session_mode = job["mode"]
        if self.adapter.name == "windows-check":
            mode, session_mode = "正在核对本机原生会话候选", "unverified"
        self.send(task, event("running", f"{ADAPTERS[self.adapter.name]}已定位 {job['alias']}，{mode}。",
                              {"project": job["alias"], "session": job["session"], "session_mode": session_mode,
                               "adapter": ADAPTERS[self.adapter.name]}), per_lease=True)

    def deliver(self, task, job):
        body = json.loads(job["event"])
        # After expiry the relay can return a claimed task to accepted before replay.
        if body["status"] in ("succeeded", "followup"):
            self.send(task, event("running", "已核对本地交付记录，正在补发已有回执。", {
                "adapter": body["details"]["adapter"], "project": job["alias"]}), per_lease=True)
        self.send_outcome(task, job["id"], body)

    def send_outcome(self, task, job_id, body):
        try:
            self.send(task, body)
        except RemoteError as exc:
            if body["status"] != "followup" or exc.status not in (403, 409):
                raise
            current = next((t for t in self.client.call("/api/threads/" + task["thread_id"])["tasks"]
                            if t["id"] == task["id"]), {})
            step = current.get("discussion", {})
            if (current.get("status") != "running" or step.get("reply_to") != body["reply_to"]
                    or step.get("remaining_followups") != 0):
                raise
            # Another dispatch used the last slot or the peer's authorization changed while the
            # model was reasoning. Close transparently rather than retrying or inventing a reply.
            failure = event("failed", "对方的会商授权或本帖剩余任务数已变化，牵头成员的追问未送出。")
            self.journal.attach(job_id, failure)
            self.send(task, failure)
        self.journal.mark_sent(job_id)

    def unknown(self, task, job):
        tid = self.job_id(task)
        turn = self.journal.db.execute("SELECT event FROM turns WHERE task_id=?", (tid,)).fetchone()
        if turn:
            body = json.loads(turn["event"])
        else:
            body = event("decision", "本地核对未找到完成回执。请选择批准按结果未知关闭，或拒绝并结束任务。", {
                "action": "product", "version": task["version"], "blockers": "执行状态未明，已停止自动重试。"})
        self.journal.attach(tid, body)
        self.deliver(task, self.journal.job(tid))

    def process(self, task, heartbeat):
        tid = self.job_id(task)
        journal_task = task | {"id": tid}
        job = self.journal.job(tid)
        if job and job["phase"] in ("ready", "sent", "unverified"):
            body = json.loads(job["event"])
            if body["status"] == "decision" and task.get("approved"):
                self.journal.attach(tid, event("failed", "经用户确认，以结果未知关闭。工作进程没有再次执行。"))
            self.deliver(task, self.journal.job(tid))
            return
        if not job and (task.get("started_at") or task.get("previous_status") == "running"):
            self.journal.record_unmapped(journal_task)
            job = self.journal.job(tid)
        if job and job["phase"] == "executing":
            self.unknown(task, job)
            return
        if task["action"] not in {"inspect", "plan"}:
            self.send(task, event("failed", f"{ADAPTERS[self.adapter.name]}只支持只读检查或方案规划，所选动作未执行。"))
            return
        discussion = task.get("discussion")
        bounded_general = (
            not discussion
            and self.adapter.name != "fixture"
            and (
                task["action"] == "plan"
                or str(task.get("version") or "").startswith(BOUNDED_TASK_PREFIXES)
            )
        )
        if not discussion and not bounded_general:
            if task["action"] != "inspect":
                self.send(task, event("failed", f"{ADAPTERS[self.adapter.name]}只支持读取测试项目版本，所选动作未执行。"))
                return
            if task["goal"].strip().strip("。.!！").casefold() not in VERSION_GOALS:
                self.send(task, event("failed", "当前适配器支持的任务目标为“读取测试项目版本”。该请求未执行。"))
                return
            context = task.get("context", "").strip().rstrip("。.!！").casefold()
            acceptance = task["acceptance"].strip().rstrip("。.!！").casefold()
            if context not in VERSION_CONTEXTS or acceptance not in VERSION_CHECKS:
                self.send(task, event("failed", "当前适配器无法核验此上下文或验收标准，未执行。"
                                      "样例使用上下文“只读版本核验”、验收标准“返回版本及校验摘要”。"))
                return
        project, reason = self.catalog.resolve(task["scope"], task.get("hint", ""))
        if not project:
            # A peer cannot change the other machine's catalog or answer on behalf of the owner.
            clarify = not discussion or (discussion.get("stage") == "direct" and task["version"] == "mobile-question-v1")
            self.send(task, event("clarification" if clarify else "failed", reason), per_lease=True)
            return
        if job:
            planned = self.journal.db.execute("SELECT adapter FROM sessions WHERE id=?", (job["session"],)).fetchone()
            if not planned or self.adapter.name != planned["adapter"]:
                self.send(task, event("failed", "工作进程采用的适配器已变化，请核对后重新派发。"))
                return
        if job and (job["project"] != str(project.path) or job["alias"] != project.alias):
            self.send(task, event("failed", "本地项目映射已变化，请核对后重新派发。"))
            return
        job = job or self.journal.plan(journal_task, project, self.adapter.name)
        self.running(task, job)
        if heartbeat.lost.is_set() or getattr(heartbeat, "cancelled", None) and heartbeat.cancelled.is_set():
            return
        self.journal.executing(tid)
        prev_hb = getattr(_CURRENT_HEARTBEAT, "current", None)
        _CURRENT_HEARTBEAT.current = heartbeat
        self._active_heartbeat = heartbeat
        try:
            if discussion:
                from .discussion import discuss
                body = discuss(self.adapter.name, task, project)
            elif bounded_general:
                from .discussion import execute_bounded_task
                body = execute_bounded_task(self.adapter.name, task, project)
            else:
                body = self.adapter.inspect(project, job, self.journal.db)
        except RuntimeError as exc:
            if getattr(heartbeat, "cancelled", None) and heartbeat.cancelled.is_set():
                return
            from .codex_reader import CodexReadError, CodexOutcomeUnknown
            if isinstance(exc, CodexOutcomeUnknown):
                self.unknown(task, job)
                return
            if not isinstance(exc, CodexReadError):
                raise
            body = event("failed", "本轮未通过校验：" + str(exc))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            if getattr(heartbeat, "cancelled", None) and heartbeat.cancelled.is_set():
                return
            # Unexpected crashes leave the executing marker, which forces reconciliation.
            LOG.info("fixture rejected: %s", type(exc).__name__)
            body = event("failed", "无法读取项目材料，请在接单机器核对已登记的目录与文件。")
        finally:
            _CURRENT_HEARTBEAT.current = prev_hb
            self._active_heartbeat = None
        if getattr(heartbeat, "cancelled", None) and heartbeat.cancelled.is_set():
            return
        self.journal.attach(tid, body, turn=body["status"] in ("succeeded", "followup"))
        if not heartbeat.lost.is_set():
            self.send_outcome(task, tid, body)

    def once(self):
        with self.journal.exclusive() as owned:
            if not owned:
                return False
            self.journal.reconcile(self.client)
            task = self.client.call("/api/claim", {"instance": self.journal.instance}).get("task")
            if not task:
                return False
            if task.get("target") != self.agent:
                raise RemoteError("领取身份与工作进程不一致。")
            with Heartbeat(self.client, task) as heartbeat:
                self.process(task, heartbeat)
            return True


def main():
    parser = argparse.ArgumentParser(description="出站 RelayDesk 只读测试工作进程")
    for name in ("url", "agent", "catalog", "journal"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--adapter", choices=tuple(ADAPTERS), default="fixture")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--ca-file", type=Path, help="专用 HTTPS 中继的 CA PEM 文件")
    parser.add_argument("--once", action="store_true", help="最多处理一单后退出")
    parser.add_argument("--poll", type=float, default=1.5, help="空闲轮询间隔（秒）")
    args = parser.parse_args()
    if args.poll <= 0:
        parser.error("--poll 必须大于零")
    token = args.token_file.read_text(encoding="utf-8-sig").strip() if args.token_file else os.getenv("RELAY_AGENT_TOKEN")
    if not token:
        parser.error("请提供 RELAY_AGENT_TOKEN 或 --token-file")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    client = Client(args.url, token, args.ca_file)
    from .runtime import OwnerBusy, worker_owner
    stack = ExitStack()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: stop.set())
        except (ValueError, OSError):
            pass
    try:
        stack.enter_context(worker_owner(args.agent, client.url, token))
        journal = Journal(args.journal, args.agent, client.url)
        stack.callback(journal.db.close)
        worker = Worker(client, args.agent, Catalog(args.catalog), journal, VersionAdapter(args.adapter))
        consecutive_errors = 0
        while not stop.is_set():
            try:
                claimed = worker.once()
                consecutive_errors = 0
            except RemoteError as exc:
                LOG.warning("%s", exc)
                if args.once:
                    return 1
                claimed = False
                consecutive_errors += 1
                backoff = min(30.0, args.poll * (2 ** min(consecutive_errors - 1, 5)))
                backoff += random.uniform(0.0, min(0.5, backoff * 0.1))
                stop.wait(backoff)
                continue
            if args.once:
                return 0
            if not claimed:
                stop.wait(args.poll)
        return 0
    except KeyboardInterrupt:
        return 0
    except OwnerBusy as exc:
        LOG.error("%s", exc)
        return 2
    finally:
        stack.close()


if __name__ == "__main__":
    raise SystemExit(main())
