"""Bridge reciprocal tasks to the member's existing mailbox one poll at a time."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sqlite3

from .cloud_worker import deadline, encode, load_message, prepare_mailbox, publish_once, remove_request, validate_reply, validate_request, valid_id
from .worker import RemoteError
from .pair_client import transient


ROOT = "/api/pair/links"
SCHEMA = """CREATE TABLE IF NOT EXISTS peer_mail (
    task TEXT PRIMARY KEY, link TEXT NOT NULL, thread TEXT NOT NULL, actor TEXT NOT NULL,
    folder TEXT NOT NULL, request TEXT NOT NULL, take_key TEXT NOT NULL, lease TEXT,
    answer TEXT, receipt TEXT, status TEXT NOT NULL DEFAULT 'open')"""


def retire(db, row, root, status, receipt=None):
    remove_request(row, root)
    with db:
        db.execute("UPDATE peer_mail SET status=?,receipt=?,lease=NULL WHERE task=?",
                   (status, encode(receipt) if receipt else None, row["task"]))


def withdraw(home, folder):
    path = Path(home) / "peer-mailbox.sqlite"
    if not path.is_file():
        return
    root = Path(folder).resolve()
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        for row in db.execute("SELECT * FROM peer_mail WHERE status='open' AND folder=?", (str(root),)).fetchall():
            retire(db, row, root, "withdrawn")


def remember(db, grant, link, item, root, expires):
    actor, tid = grant["actor"], item["task_id"]
    if not valid_id(tid) or item["target"] != actor or item["actor"] != link["peer"]:
        raise ValueError("来件的成员或任务与双向授权不符")
    body = item["goal"]
    if item.get("context"):
        body += "\n\n原帖引用：" + item["context"]
    request = dict(v=1, thread=link["thread_id"], task=tid, actor=actor, challenge=secrets.token_urlsafe(32),
                   stage="direct", prompt=body, expires_at=datetime.fromtimestamp(expires, timezone.utc).isoformat())
    validate_request(request, actor)
    with db:
        db.execute("""INSERT OR IGNORE INTO peer_mail(task,link,thread,actor,folder,request,take_key)
                   VALUES(?,?,?,?,?,?,?)""", (tid, link["id"], link["thread_id"], actor, str(root),
                                               encode(request), secrets.token_urlsafe(24)))


def deliver(client, db, row, root, pending):
    """Persist the exact outgoing payload before attempting its idempotent submission."""
    tid = row["task"]
    base = f"{ROOT}/{row['link']}/"
    request = json.loads(row["request"])
    if deadline(request["expires_at"]) <= datetime.now(timezone.utc).timestamp():
        retire(db, row, root, "expired")
        return
    if not pending and row["answer"] is None:
        retire(db, row, root, "finished-elsewhere")
        return
    lease, answer = row["lease"], row["answer"]
    if pending:
        held = client.call(base + "take", {"task_id": tid, "key": row["take_key"]})
        if held.get("task_id") != tid or held.get("status") != "running" or not isinstance(held.get("lease"), str) or not held["lease"]:
            raise RemoteError("中继接单回执与本机登记不符", 503)
        lease = held["lease"]
        if row["lease"] != lease:
            with db:
                db.execute("UPDATE peer_mail SET lease=? WHERE task=?", (lease, tid))
        if answer is None:
            # On restart the same envelope and challenge must reach the original chat.
            publish_once(root / "requests" / (tid + ".json"), request)
            try:
                reply = load_message(root / "replies" / (tid + ".json"))
            except FileNotFoundError:
                return
            answer = validate_reply(reply, request)
            with db:
                db.execute("UPDATE peer_mail SET answer=? WHERE task=?", (answer, tid))
    if answer is not None and lease:
        receipt = client.call(base + "answer", {"task_id": tid, "lease": lease,
                              "text": answer, "key": row["take_key"] + "/reply"})
        if (receipt.get("thread_id") != row["thread"] or receipt.get("task_id") != tid
                or receipt.get("status") != "succeeded" or not valid_id(receipt.get("id"))):
            raise RemoteError("中继交付回执与本机登记不符", 503)
        retire(db, row, root, "delivered", {k: receipt[k] for k in ("id", "thread_id", "task_id", "status")})


def poll(client, grant, home, folder):
    """Scan the full outstanding list for every authorized link, even if the primary task is busy."""
    try:
        links = client.call(ROOT)["links"]
    except RemoteError as error:
        if error.status not in {403, 404}:
            raise
        # Single-task devices and older relays remain on the ordinary assignment path.
        links = []
    path = Path(home) / "peer-mailbox.sqlite"
    if not links and not path.is_file():
        return
    root = prepare_mailbox(folder, grant["actor"])
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute(SCHEMA)
        active = {link["id"]: link for link in links}
        opened = db.execute("SELECT * FROM peer_mail WHERE status='open' AND actor=? AND folder=?",
                            (grant["actor"], str(root))).fetchall()
        for row in opened:
            if row["link"] not in active:
                retire(db, row, root, "withdrawn")
        retry = None
        for lid, link in active.items():
            if not valid_id(lid) or not valid_id(link["thread_id"]):
                raise ValueError("互通原帖或授权标识无效")
            try:
                inbox = client.call(f"{ROOT}/{lid}/inbox", {})
                items = {item["task_id"]: item for item in inbox["pending"]}
                expires = min(deadline(inbox["link_expires_at"]), grant["device_until"])
            except RemoteError as error:
                if transient(error):
                    retry = error
                    continue
                if error.status not in {403, 404}:
                    raise
                items, expires = {}, 0
            if expires <= datetime.now(timezone.utc).timestamp():
                items, expires = {}, 0
            for item in items.values():
                if item["status"] == "queued":
                    remember(db, grant, link, item, root, expires)
            rows = db.execute("SELECT * FROM peer_mail WHERE link=? AND status='open' AND actor=? AND folder=?",
                              (lid, grant["actor"], str(root))).fetchall()
            for row in rows:
                if expires == 0:
                    retire(db, row, root, "withdrawn")
                    continue
                try:
                    deliver(client, db, row, root, row["task"] in items)
                except RemoteError as error:
                    if transient(error):
                        retry = error
                        continue
                    if error.status not in {403, 404, 409}:
                        raise
                    retire(db, row, root, "unavailable")
                except (ValueError, FileExistsError):
                    # One corrupt/replaced file must never prevent other tasks from being received.
                    retire(db, row, root, "local-conflict")
        if retry:
            raise retry
