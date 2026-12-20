"""Authenticated one-task relay to a dedicated, optionally synchronized agent mailbox."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
import time
import uuid

from .discussion import STAGES
from .pair_registry import ACTOR
from .public_text import PRIVATE_MATERIAL
from .worker import Journal, RemoteError

MEMBER_FILE = ".relaydesk-member.json"
MAX_BYTES = 32768
LIFETIME = 24 * 3600
REQUEST_KEYS = {"v", "actor", "thread", "task", "challenge", "expires_at", "stage", "prompt"}
REPLY_KEYS = {"v", "actor", "thread", "task", "challenge", "text"}
TERMINAL = {"succeeded", "failed"}


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("邮箱 JSON 包含重复字段")
        result[key] = value
    return result


def load_message(path):
    path = Path(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or path.is_symlink() or before.st_size > MAX_BYTES:
        raise ValueError("邮箱条目必须是限长普通文件")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as file:
        current = os.fstat(file.fileno())
        if not stat.S_ISREG(current.st_mode) or not os.path.samestat(before, current):
            raise ValueError("邮箱条目读取时已变化")
        raw = file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("邮箱正文过大")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError("邮箱 JSON 无效") from exc
    if not isinstance(value, dict):
        raise ValueError("邮箱消息应为 JSON 对象")
    return value


def publish_once(path, value):
    """Publish a complete file once; a different incumbent is never replaced."""
    path = Path(path)
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise ValueError("邮箱正文过大")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".publish-", delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            if encode(load_message(path)) == encode(value):
                return False
            raise FileExistsError("同名邮箱条目内容不同，保留原文") from None
    finally:
        tmp.unlink(missing_ok=True)


def prepare_mailbox(folder, actor):
    from .pair_client import private_directory
    if not isinstance(actor, str) or not ACTOR.fullmatch(actor):
        raise ValueError("无效的邮箱成员名")
    root = Path(folder)
    private_directory(root)
    root = root.resolve(strict=True)
    marker = root / MEMBER_FILE
    if not marker.exists():
        if any(p.name not in {"requests", "replies", MEMBER_FILE} and not p.name.startswith(".publish-")
               for p in root.iterdir()):
            raise ValueError("请选择该成员专属的空邮箱目录")
        for name in ("requests", "replies"):
            directory = root / name
            if directory.exists() and (directory.is_symlink() or any(directory.iterdir())):
                raise ValueError("未绑定成员的邮箱已有内容，请由机主核对")
        publish_once(marker, {"v": 1, "actor": actor})
    if encode(load_message(marker)) != encode({"v": 1, "actor": actor}):
        raise ValueError("该邮箱已经绑定其他成员")
    for name in ("requests", "replies"):
        private_directory(root / name)
    return root


def valid_id(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def deadline(value):
    if not isinstance(value, str):
        raise ValueError("邮箱期限无效")
    try:
        t = datetime.fromisoformat(value)
        if t.tzinfo is None:
            raise ValueError
        return t.timestamp()
    except (ValueError, OSError, OverflowError) as exc:
        raise ValueError("邮箱期限无效") from exc


def validate_request(request, actor, *, now=None):
    if (not isinstance(request, dict) or set(request) != REQUEST_KEYS or type(request["v"]) is not int
            or request["v"] != 1 or request["actor"] != actor or not isinstance(actor, str) or not ACTOR.fullmatch(actor)
            or not all(valid_id(request[k]) for k in ("thread", "task"))
            or not isinstance(request["challenge"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", request["challenge"])
            or not isinstance(request["stage"], str) or request["stage"] not in STAGES
            or not isinstance(request["prompt"], str) or not request["prompt"].strip()
            or PRIVATE_MATERIAL.search(request["prompt"])):
        raise ValueError("邮箱请求字段或公开正文无效")
    if len(request["prompt"].encode("utf-8")) > MAX_BYTES:
        raise ValueError("邮箱问题过长")
    if deadline(request["expires_at"]) <= (time.time() if now is None else now):
        raise ValueError("邮箱请求已到期")
    return request


def validate_reply(reply, request, *, now=None):
    if not isinstance(request, dict) or "actor" not in request:
        raise ValueError("缺少有效的原始邮箱请求")
    validate_request(request, request["actor"], now=now)
    if (not isinstance(reply, dict) or set(reply) != REPLY_KEYS or type(reply["v"]) is not int
            or any(reply[k] != request[k] for k in ("v", "actor", "thread", "task", "challenge"))
            or not isinstance(reply["text"], str) or not reply["text"].strip()
            or len(reply["text"]) > 4000 or PRIVATE_MATERIAL.search(reply["text"])
            or request["challenge"] in reply["text"]):
        raise ValueError("云端回复未通过成员、任务、挑战或公开正文核验")
    reply["text"].encode("utf-8")  # validate UTF-8 even for JSON-escaped surrogate code points
    return reply["text"]


def make_request(grant, task):
    step = task.get("discussion", {})
    stage = step.get("stage")
    if stage not in STAGES:
        raise ValueError("该任务未包含支持的讨论步骤")
    fields = {"目标": task["goal"]}
    if stage in {"ask", "direct"}:
        fields.update({"上下文": task.get("context", ""), "验收": task.get("acceptance", "")})
    if stage in {"answer", "summary"}:
        fields["对方提问"] = step["question"]
    if stage == "summary":
        fields["对方原文"] = step["answer"]
    # Only the particular public question/answer travels. Tokens, journal, catalog,
    # local documents, unrelated thread messages and native IDs all remain private.
    until = min(time.time() + LIFETIME, grant["device_until"])
    result = dict(v=1, actor=grant["actor"], thread=grant["thread"], task=grant["task"],
                  challenge=secrets.token_urlsafe(32), expires_at=datetime.fromtimestamp(until, timezone.utc).isoformat(),
                  stage=stage, prompt=STAGES[stage] + "\n" + json.dumps(fields, ensure_ascii=False))
    if step.get("round", 1) > 1:
        # Keep the most recent complete exchanges that fit alongside the current question.
        history = step.get("exchanges", [])
        if stage == "summary":
            history = history[:-1]  # The current verified answer is already included in full.
        for index in range(len(history) - 1, -1, -1):
            fields["此前问答"] = history[index:]
            prompt = STAGES[stage] + "\n" + json.dumps(fields, ensure_ascii=False)
            if len(encode(result | {"prompt": prompt}).encode("utf-8")) > MAX_BYTES:
                break
            result["prompt"] = prompt
    validate_request(result, grant["actor"])
    if len(encode(result).encode("utf-8")) > MAX_BYTES:
        raise ValueError("该问题超出邮箱传输上限")
    return result


SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_exchange (
    task TEXT PRIMARY KEY, thread TEXT NOT NULL, actor TEXT NOT NULL, folder TEXT NOT NULL,
    request TEXT, lease TEXT, published INTEGER NOT NULL DEFAULT 0, event TEXT, closed INTEGER NOT NULL DEFAULT 0);
"""


def remove_request(row, root):
    if not row or not row["request"] or row["folder"] != str(root):
        return
    request = json.loads(row["request"])
    path = root / "requests" / (request["task"] + ".json")
    try:
        if not path.parent.is_symlink() and encode(load_message(path)) == encode(request):
            path.unlink()
    except (FileNotFoundError, ValueError):
        pass  # A replacement or malformed entry is not ours to remove.


def withdraw_mailbox(home, folder):
    """Withdraw only requests recorded by this journal; no network, no third-party replies."""
    if folder:
        from .peer_mailbox import withdraw
        withdraw(home, folder)
    path = Path(home) / "worker.sqlite"
    if not path.is_file() or not folder:
        return
    root = Path(folder).resolve()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_exchange'").fetchone():
            return
        with db:
            for row in db.execute("SELECT * FROM cloud_exchange WHERE closed=0 AND folder=?", (str(root),)):
                cancel_local(db, row, root)


def cancel_local(db, row, root):
    body = {"status": "failed", "text": "设备授权已结束，本次云端挑战已撤回。", "details": {}}
    with db:
        db.execute("UPDATE cloud_exchange SET event=? WHERE task=?", (encode(body), row["task"]))
    remove_request(row, root)
    with db:
        db.execute("UPDATE cloud_exchange SET closed=1 WHERE task=?", (row["task"],))


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def store_event(db, tid, status, text, details=None):
    value = {"status": status, "text": text, "details": details or {}}
    with db:
        db.execute("UPDATE cloud_exchange SET event=? WHERE task=?", (encode(value), tid))
    return value


def send_event(client, tid, lease, value):
    salt = lease if value["status"] == "running" else ""
    key = hashlib.sha256((tid + salt + encode(value)).encode("utf-8")).hexdigest()
    client.call(f"/api/tasks/{tid}/events", value | {"key": key, "lease": lease})


def get_lease(client, grant, task, row, instance):
    tid = grant["task"]
    if row and row["lease"]:
        try:
            client.call(f"/api/tasks/{tid}/renew", {"lease": row["lease"]})
            return row["lease"], task
        except RemoteError as exc:
            if exc.status != 409:
                raise
    claim = client.call(f"/api/tasks/{tid}/claim", {"instance": instance}).get("task")
    if not claim:
        return None, task
    if (claim["id"], claim["thread_id"], claim["target"]) != (tid, grant["thread"], grant["actor"]):
        raise ValueError("中继领单回执与指定成员、帖子、任务不符")
    return claim["lease"], claim


def mailbox_step(client, grant, task, home, folder):
    """Perform a single nonblocking, authenticated mailbox poll for Pair Client."""
    home = Path(home)
    if not folder:
        raise ValueError("云端适配器需要专属 --mailbox 目录")
    if not valid_id(grant["task"]) or not valid_id(grant["thread"]) or (
            task["id"], task["thread_id"], task["target"]) != (grant["task"], grant["thread"], grant["actor"]):
        raise ValueError("云端成员、原帖或派单不一致")
    if "scope" in grant and task.get("scope") != grant["scope"]:
        raise ValueError("云端派单超出该设备项目范围")
    candidate, state = Path(folder).resolve(), home.resolve()
    if candidate.is_relative_to(state) or state.is_relative_to(candidate):
        raise ValueError("专属云端邮箱应与设备凭据目录分开")
    if grant["device_until"] <= time.time():
        withdraw_mailbox(home, folder)
        raise RemoteError("云端设备授权已到期", 401)
    root = prepare_mailbox(folder, grant["actor"])
    tid = grant["task"]
    if task.get("started_at") and not (home / "worker.sqlite").is_file():
        raise ValueError("领单已开始，请恢复原有设备日志")
    journal = Journal(home / "worker.sqlite", grant["actor"], client.url)
    try:
        with journal.exclusive() as owned:
            if owned:
                journal.db.executescript(SCHEMA)
                advance(client, grant, task, root, journal)
    finally:
        journal.db.close()


def advance(client, grant, task, root, journal):
    db, tid = journal.db, grant["task"]
    with db:
        for former in db.execute("SELECT * FROM cloud_exchange WHERE closed=0 AND task<>? AND actor=? AND folder=?",
                                 (tid, grant["actor"], str(root))):
            cancel_local(db, former, root)
    row = db.execute("SELECT * FROM cloud_exchange WHERE task=?", (tid,)).fetchone()
    if row and (row["folder"], row["actor"], row["thread"]) != (str(root), grant["actor"], grant["thread"]):
        raise ValueError("既有云端任务的邮箱、成员或帖子不一致")
    if task["status"] in TERMINAL:
        remove_request(row, root)
        with db:
            db.execute("UPDATE cloud_exchange SET closed=1,lease=NULL WHERE task=?", (tid,))
        return
    if task["status"] not in {"queued", "accepted", "running"}:
        return
    lease, claimed = get_lease(client, grant, task, row, journal.instance)
    if not lease:
        return
    if row is None:
        request = None
        blocked = None
        if claimed.get("started_at") or claimed.get("previous_status") == "running":
            blocked = ("decision", "原任务已开始，设备缺少原有云端挑战记录，请机主核对并按结果未知关闭。",
                       {"action": "product", "version": claimed["version"]})
        elif claimed["action"] != "inspect" or not claimed.get("discussion"):
            blocked = ("failed", "此单是操作或初始化检查。邮箱桥只转交会商问题，云端未执行此单。", {})
        else:
            try:
                request = make_request(grant, claimed)
            except ValueError:
                blocked = ("failed", "问题的公开字段或长度不符合邮箱契约，未发送给云端。", {})
        with db:
            db.execute("INSERT INTO cloud_exchange(task,thread,actor,folder,request,lease) VALUES(?,?,?,?,?,?)",
                       (tid, grant["thread"], grant["actor"], str(root), encode(request) if request else None, lease))
            if blocked:
                body = {"status": blocked[0], "text": blocked[1], "details": blocked[2]}
                db.execute("UPDATE cloud_exchange SET event=? WHERE task=?", (encode(body), tid))
    else:
        with db:
            db.execute("UPDATE cloud_exchange SET lease=? WHERE task=?", (lease, tid))
    row = db.execute("SELECT * FROM cloud_exchange WHERE task=?", (tid,)).fetchone()
    request = json.loads(row["request"]) if row["request"] else None
    result = json.loads(row["event"]) if row["event"] else None
    if result and result["status"] == "decision" and claimed.get("approved"):
        result = store_event(db, tid, "failed", "机主已批准按结果未知关闭，邮箱桥没有重新投递。")
    if request and deadline(request["expires_at"]) <= time.time():
        remove_request(row, root)
        result = store_event(db, tid, "failed", "本次云端挑战已到期，未接收迟到的回复。")
    if request and (not result or result["status"] == "succeeded"):
        running = {"status": "running", "text": "正在等待独立云端成员的答复。", "details": {}}
        send_event(client, tid, lease, running)
    if result is None:
        req_path = root / "requests" / (tid + ".json")
        if not row["published"]:
            try:
                publish_once(req_path, request)
            except (FileExistsError, ValueError):
                result = store_event(db, tid, "failed", "邮箱已有冲突的任务条目，未覆盖或转交。")
            else:
                with db:
                    db.execute("UPDATE cloud_exchange SET published=1 WHERE task=?", (tid,))
        if result is None:
            try:
                if encode(load_message(req_path)) != encode(request):
                    raise ValueError("请求内容已变化")
                reply = load_message(root / "replies" / (tid + ".json"))
                text = validate_reply(reply, request)
            except FileNotFoundError:
                return
            except ValueError:
                # An invalid or stale response never becomes a statement by the remote agent.
                result = store_event(db, tid, "failed", "邮箱原文与已授权的成员、任务、挑战或公开正文要求不符。")
            else:
                result = store_event(db, tid, "succeeded", text, {
                    "adapter": "云端成员专属邮箱", "conclusion": text,
                    "verification": "已核对该成员邮箱的原始回复、任务与本次挑战"})
    send_event(client, tid, lease, result)
    remove_request(row, root)
    with db:
        db.execute("UPDATE cloud_exchange SET closed=1,lease=NULL WHERE task=?", (tid,))
