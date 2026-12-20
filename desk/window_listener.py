"""Request that Windows open one opted-in native Codex chat when its post receives mail."""
import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import uuid

from . import chat_window, codex_reader
from .cloud_actor import Mailbox, canonical_id, read_json
from .handoff_route import Undecided, native_thread
from .pair_client import private_directory
from .peer_chat import device_home


MARKER = ".auto-open-enabled"
SCHEMA = """
CREATE TABLE IF NOT EXISTS auto_open(
    slot INTEGER PRIMARY KEY CHECK(slot=1), actor TEXT, session TEXT, cwd TEXT,
    post TEXT, mailbox TEXT, device TEXT, enabled INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_open_notice(
    session TEXT, post TEXT, device TEXT, task TEXT, status TEXT, reason TEXT, attempt TEXT,
    PRIMARY KEY(session,post,device,task)
);
CREATE TABLE IF NOT EXISTS native_wake_target(
    slot INTEGER PRIMARY KEY CHECK(slot=1), session TEXT, post TEXT, device TEXT
);
CREATE TABLE IF NOT EXISTS native_wake_notice(
    session TEXT, post TEXT, device TEXT, task TEXT, status TEXT, retry_at REAL,
    PRIMARY KEY(session,post,device,task)
);
"""


def local_db(home):
    if not (home / "chat-window.sqlite").is_file():
        raise ValueError("请先在目标聊天用 chat_window 绑定原帖")
    db = sqlite3.connect((home / "chat-window.sqlite").resolve().as_uri() + "?mode=rw", uri=True, timeout=8)
    db.row_factory = sqlite3.Row
    return db


def config(db):
    return db.execute("SELECT * FROM auto_open WHERE slot=1").fetchone()


def bound(db, home, actor, folder, session):
    device = read_json(home / "device.json", 4096)
    key = device.get("device")
    if device.get("actor") != actor or not isinstance(key, str) or not key:
        raise ValueError("设备成员不符")
    row = db.execute("SELECT * FROM binding WHERE slot=1").fetchone()
    if (not row or row["window"] != chat_window.digest(canonical_id(session))
            or row["device"] != chat_window.digest(key) or not codex_reader.same_project(row["mailbox"], folder)):
        raise ValueError("聊天、设备、邮箱与现有绑定不符")
    return row


def wake_listener(folder):
    # Wake the directory subscription after an opt-in, opt-out or manual retry.
    # The notification has no transfer data; only validated JSON requests are consumed.
    with tempfile.NamedTemporaryFile(dir=Path(folder) / "requests", prefix=".window-change-"):
        pass


def native_enabled(db, key):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_wake_target'").fetchone():
        return False
    return db.execute("SELECT 1 FROM native_wake_target WHERE slot=1 AND session=? AND post=? AND device=?",
                      key).fetchone() is not None


def enable(actor, home, folder, project=None, *, event_wake=False):
    session = canonical_id(os.environ.get("CODEX_THREAD_ID"))
    if not (home / "chat-window.sqlite").is_file():
        raise ValueError("请先在目标聊天用 chat_window 绑定原帖")
    private_directory(home)
    native = native_thread(Path.cwd(), session)
    cwd = Path(native["cwd"]).resolve(strict=True)
    if project is not None:
        if not codex_reader.same_project(project, cwd):
            raise ValueError("指定项目与原生聊天的工作目录不同")
    elif not Path.cwd().resolve().is_relative_to(cwd):
        raise ValueError("请从原生项目内运行，或用 --project 指定该聊天的实际项目")
    with closing(local_db(home)) as db, db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        row = bound(db, home, actor, folder, session)
        db.execute("INSERT OR REPLACE INTO auto_open VALUES(1,?,?,?,?,?,?,1)",
                   (actor, session, str(cwd), row["post"], row["mailbox"], row["device"]))
        if event_wake:
            db.execute("INSERT OR REPLACE INTO native_wake_target VALUES(1,?,?,?)",
                       (session, row["post"], row["device"]))
        else:
            db.execute("DELETE FROM native_wake_target")
        (home / MARKER).touch(mode=0o600, exist_ok=True)
    wake_listener(folder)
    return {"enabled": True, "post": row["post"], "action": "event-wake" if event_wake else "open-chat"}


def control(home, actor, operation):
    marker = home / MARKER
    if not marker.is_file():
        return {"enabled": False}
    with closing(local_db(home)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = config(db)
        if not row or row["actor"] != actor or not row["enabled"]:
            return {"enabled": False}
        if operation == "disable-auto-open":
            db.execute("UPDATE auto_open SET enabled=0 WHERE slot=1")
            marker.unlink(missing_ok=True)
            return {"enabled": False}
        key = (row["session"], row["post"], row["device"])
        try:
            actual = bound(db, home, actor, row["mailbox"], row["session"])
            ready = actual["post"] == row["post"] and actual["device"] == row["device"]
        except (ValueError, OSError):
            ready = False
        if operation == "retry":
            if not ready or os.environ.get("CODEX_THREAD_ID") != row["session"]:
                raise ValueError("请在已启用且仍绑定此帖的原 Windows 聊天中重试")
            db.execute("""DELETE FROM auto_open_notice WHERE session=? AND post=? AND device=?
                          AND status IN ('failed','opening')""", key)
            if native_enabled(db, key):
                db.execute("""DELETE FROM native_wake_notice WHERE session=? AND post=? AND device=?
                              AND status IN ('unavailable','busy','unverified')""", key)
        counts = db.execute("""SELECT status,reason,count(*) AS n FROM auto_open_notice
                               WHERE session=? AND post=? AND device=? GROUP BY status,reason""", key)
        result = {"enabled": True, "binding_valid": ready, "post": row["post"],
                  "notices": [dict(entry) for entry in counts]}
        if native_enabled(db, key):
            result["action"] = "event-wake"
            result["native"] = [dict(entry) for entry in db.execute(
                """SELECT status,count(*) AS n FROM native_wake_notice WHERE session=? AND post=? AND device=?
                   GROUP BY status""", key)]
    if operation == "retry":
        wake_listener(row["mailbox"])
    return result


def open_windows_chat(session):
    if os.name != "nt":
        raise OSError("Windows 桌面未连接")
    os.startfile("codex://threads/" + canonical_id(session))


def deliver_native(db, row, home, folder, dispatch):
    if dispatch is None:
        from .native_wake import dispatch
    key = (row["session"], row["post"], row["device"])
    box = Mailbox(folder, row["actor"])
    pending = {item["task"] for item in box.pending() if item["thread"] == row["post"]}
    known = {record["task"]: record for record in db.execute(
        "SELECT task,status,retry_at FROM native_wake_notice WHERE session=? AND post=? AND device=?", key)}
    for tid, record in known.items():
        if tid not in pending and record["retry_at"] is not None:
            db.execute("""UPDATE native_wake_notice SET status='withdrawn',retry_at=NULL
                          WHERE session=? AND post=? AND device=? AND task=?""", (*key, tid))
    db.commit()
    status = "idle"
    for tid in sorted(pending):
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not (home / MARKER).is_file() or not native_enabled(db, key) or config(db) != row:
                return "canceled"
            actual = bound(db, home, row["actor"], folder, row["session"])
            if (actual["post"], actual["device"]) != (row["post"], row["device"]):
                return "binding-changed"
            if not any(item["thread"] == row["post"] and item["task"] == tid for item in box.pending()):
                continue
            # Commit intent before contacting the owning host. A crash after submission
            # leaves this task pending locally without silently starting a second turn.
            claimed = db.execute("""INSERT INTO native_wake_notice VALUES(?,?,?,?,'sending',NULL)
                ON CONFLICT(session,post,device,task) DO UPDATE SET status='sending',retry_at=NULL
                WHERE native_wake_notice.retry_at<=?""", (*key, tid, time.time()))
            if not claimed.rowcount:
                continue
        # A dispatch in flight may immediately call chat_window next/reply. Release its
        # SQLite lock before calling the native API so that the real chat can answer.
        status = dispatch(Path(row["cwd"]), row["session"], tid, kind="mailbox", post=row["post"],
                          actor=row["actor"])
        if status not in {"started", "queued", "busy", "unavailable", "unverified", "unknown"}:
            status = "unknown"
        delay = {"busy": 30, "unavailable": 120}.get(status)
        due = time.time() + delay if delay is not None else None
        with db:
            db.execute("""UPDATE native_wake_notice SET status=?,retry_at=?
                          WHERE session=? AND post=? AND device=? AND task=?""", (status, due, *key, tid))
    return status


def notify_once(actor, home, folder, *, opener=open_windows_chat, dispatch=None):
    if not (home / MARKER).is_file():
        return "disabled"
    with closing(local_db(home)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = config(db)
            if not row or not row["enabled"] or row["actor"] != actor:
                return "disabled"
            actual = bound(db, home, actor, folder, row["session"])
            if (actual["post"], actual["device"], actual["mailbox"]) != (row["post"], row["device"], row["mailbox"]):
                return "binding-changed"
            key = (row["session"], row["post"], row["device"])
            if native_enabled(db, key):
                return deliver_native(db, row, home, folder, dispatch)
            known = {r[0] for r in db.execute(
                "SELECT task FROM auto_open_notice WHERE session=? AND post=? AND device=?", key)}
            if not any(file.stem not in known for file in (folder / "requests").glob("*.json")):
                return "idle"
            box = Mailbox(folder, actor)
            pending = [request["task"] for request in box.pending()
                       if request["thread"] == row["post"] and request["task"] not in known]
            if not pending:
                return "idle"
            attempt = uuid.uuid4().hex
            db.executemany("INSERT INTO auto_open_notice VALUES(?,?,?,?,'opening',NULL,?)",
                           [(*key, task, attempt) for task in pending])

        # Commit intent before calling the desktop. If the process stops after Windows
        # receives the URI, a new process cannot silently open the same batch twice.
        try:
            native = native_thread(Path(row["cwd"]), row["session"])
            verified = codex_reader.same_project(native["cwd"], row["cwd"])
        except (OSError, Undecided, codex_reader.CodexReadError, codex_reader.CodexOutcomeUnknown):
            verified = False
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = config(db)
            if (not current or tuple(current) != tuple(row) or not (home / MARKER).is_file()
                    or not db.execute("SELECT 1 FROM auto_open_notice WHERE attempt=? AND status='opening'", (attempt,)).fetchone()):
                return "canceled"
            actual = bound(db, home, actor, folder, row["session"])
            if (actual["post"], actual["device"], actual["mailbox"]) != (row["post"], row["device"], row["mailbox"]):
                return "binding-changed"
            remaining = any(request["thread"] == row["post"] and request["task"] in pending
                            for request in box.pending())
            if not remaining:
                status, reason = "withdrawn", None
            elif not verified:
                status, reason = "failed", "native-chat-unverified"
            else:
                try:
                    opener(row["session"])
                    status, reason = "open-requested", None
                except OSError as exc:
                    code = getattr(exc, "winerror", None) or exc.errno or "unknown"
                    status, reason = "failed", f"desktop-open-error-{code}"
            db.execute("UPDATE auto_open_notice SET status=?,reason=? WHERE attempt=?", (status, reason, attempt))
        return status


@contextmanager
def windows_changes(path):
    import _winapi
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    first = kernel.FindFirstChangeNotificationW
    first.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
    first.restype = wintypes.HANDLE
    again, close = kernel.FindNextChangeNotification, kernel.FindCloseChangeNotification
    for function in (again, close):
        function.argtypes = [wintypes.HANDLE]
        function.restype = wintypes.BOOL
    handle = first(str(Path(path).resolve(strict=True)), False, 1)  # FILE_NOTIFY_CHANGE_FILE_NAME
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())

    def wait(stop, delay):
        if stop.is_set():
            return
        # The worker signals shutdown by touching the watched directory. On the main
        # thread CPython's native wait also observes Ctrl-C for the standalone CLI.
        timeout = _winapi.INFINITE if delay is None else min(0xFFFFFFFE, int(delay * 1000) + 1)
        if _winapi.WaitForMultipleObjects([handle], False, timeout) == 0 and not again(handle):
            raise ctypes.WinError(ctypes.get_last_error())

    try:
        yield wait
    finally:
        close(handle)


def native_retry_delay(home):
    if not (home / MARKER).is_file():
        return None
    with closing(local_db(home)) as db:
        row = config(db)
        if row and row["enabled"]:
            key = (row["session"], row["post"], row["device"])
            if native_enabled(db, key):
                earliest = db.execute("""SELECT min(retry_at) FROM native_wake_notice
                                         WHERE session=? AND post=? AND device=?""", key).fetchone()[0]
                if earliest is not None:
                    return max(0, earliest - time.time())
    return None


def watch_bound_window(actor, home, mailbox, stop_event, *, change_source=windows_changes):
    from .cloud_worker import prepare_mailbox
    home, folder = Path(home), Path(mailbox)
    prepare_mailbox(folder, actor)
    # Register first. The initial pass recovers mail already delivered before login.
    with change_source(folder / "requests") as wait_for_change:
        while not stop_event.is_set():
            status = notify_once(actor, home, folder)
            delay = None if status in {"disabled","binding-changed","canceled"} else native_retry_delay(home)
            wait_for_change(stop_event, delay)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--mailbox", type=Path)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser("enable-auto-open").add_argument("--project", type=Path)
    modes.add_parser("enable-event-wake").add_argument("--project", type=Path)
    for action in ("disable-auto-open", "status", "retry", "watch"):
        modes.add_parser(action)
    args = parser.parse_args(argv)
    standard = device_home(args.actor)
    home = args.home or standard
    folder = args.mailbox or standard.parent.parent / "RelayDesk-mailboxes" / args.actor
    if args.action == "watch":
        watch_bound_window(args.actor, home, folder, threading.Event())
        return 0
    if args.action in {"enable-auto-open", "enable-event-wake"}:
        if os.name != "nt":
            raise ValueError("请在 Windows 的目标 Codex 聊天内启用")
        result = enable(args.actor, home, folder, args.project, event_wake=args.action == "enable-event-wake")
    else:
        result = control(home, args.actor, args.action)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, sqlite3.Error, codex_reader.CodexReadError, codex_reader.CodexOutcomeUnknown) as exc:
        raise SystemExit(str(exc)) from None
