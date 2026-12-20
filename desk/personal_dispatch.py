"""Owner's mobile worklist. Short dispatch reuses ordinary single-recipient questions."""
from copy import copy
from contextlib import closing
from pathlib import Path
import sqlite3
import time

from .pair_registry import identity as paired_identity
from .store import Fault, string


def authorize(store, actor):
    if actor != store.owner_id or store._identity(actor)["role"] != "user":
        raise Fault(403, "仅机主可以使用个人调度台")


def targets(store, db, owner):
    scopes = set(store._identity(owner)["scopes"])
    available = {}
    for actor, info in tuple(store.identities.items()):
        if info.get("role") != "agent" or not info.get("token_hash") or info.get("bound_task"):
            continue
        try:
            store.require_grant(db, actor, info)
        except Fault as exc:
            if exc.status != 403:
                raise
            continue
        shared = scopes.intersection(info["scopes"])
        if shared:
            available[actor] = sorted(shared)
    if any(row[1] == "pairing" for row in db.execute("PRAGMA database_list")):
        columns = {r[1] for r in db.execute("PRAGMA pairing.table_info(grants)")}
        if "follow_after" in columns:
            rows = db.execute("""SELECT actor,scope FROM pairing.grants WHERE follow_after IS NOT NULL
                AND revoked=0 AND device_until>? AND code_hash IS NULL AND device_hash IS NOT NULL""",
                              (time.time(),))
            for actor, scope in rows:
                if scope in scopes:
                    available[actor] = [scope]
    return available


def worklist(store, db, owner):
    authorize(store, owner)
    scopes = store._identity(owner)["scopes"]
    slots = ",".join("?" for _ in scopes) or "NULL"
    where = f" FROM tasks t JOIN threads p ON t.thread_id=p.id WHERE p.scope IN ({slots}) AND t.status NOT IN ('failed','succeeded')"
    total = db.execute("SELECT count(*)" + where, scopes).fetchone()[0]
    rows = db.execute("""SELECT t.id,t.thread_id,p.title AS thread_title,p.scope,t.actor,t.target,t.goal,
        t.status,t.approved,t.lease_end,coalesce((SELECT max(m.at) FROM messages m WHERE m.task_id=t.id),
        t.enqueued_at) AS updated_at""" + where + " ORDER BY updated_at DESC,t.rowid DESC LIMIT 50", scopes)
    tasks = [store._public_task(row, owner) for row in rows]
    return {"tasks": tasks, "total": total, "exchanges": exchanges(db, scopes),
            "channel_replies": channel_replies(Path(store.db_path).parent, db, scopes), "targets": [
        {"id": key, "scopes": value} for key, value in targets(store, db, owner).items()]}


def channel_replies(state, db, scopes):
    """Read observed channel text for the already-authorized owner's visible, open tasks."""
    journal = Path(state) / "pages-proof" / "pages.sqlite"
    if not scopes or journal.parent.is_symlink() or journal.is_symlink() or not journal.is_file():
        return []
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as source:
        source.execute("BEGIN")
        if not source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pages_observed_reply'").fetchone():
            return []
        rows = source.execute("""SELECT t.thread,t.task,t.actor,r.text,r.at
            FROM pages_observed_reply r JOIN pages_ticket t ON t.actor=r.actor AND t.task=r.task
            WHERE t.message IS NULL AND t.delivered_at IS NULL
            ORDER BY r.at DESC,r.reference DESC""").fetchall()
    if not rows:
        return []
    slots = ",".join("?" for _ in scopes)
    visible = {tuple(row) for row in db.execute(f"""SELECT t.thread_id,t.id,t.target
        FROM tasks t JOIN threads p ON p.id=t.thread_id
        WHERE p.scope IN ({slots}) AND t.status NOT IN ('succeeded','failed')""", scopes)}
    return [{"thread_id": thread, "task_id": task, "text": text, "at": at,
             "source": "ChatGPT Space", "status": "unverified"}
            for thread, task, actor, text, at in rows if (thread, task, actor) in visible]


def exchanges(db, scopes):
    """Count dispatched tasks and recipient-authored receipts within each visible thread."""
    slots = ",".join("?" for _ in scopes) or "NULL"
    rows = db.execute(f"""
        WITH sent AS (
            SELECT t.thread_id, t.id AS task_id, t.actor AS sender, t.target AS recipient,
                   min(m.rowid) AS dispatch_seq, min(m.at) AS sent_at
            FROM threads p JOIN tasks t ON t.thread_id=p.id
            JOIN messages m ON m.task_id=t.id AND m.thread_id=p.id AND m.kind='dispatch'
                            AND m.actor=t.actor AND m.target=t.target
            WHERE p.scope IN ({slots})
            GROUP BY t.id
        )
        SELECT s.*, max(m.at) AS answered_at
        FROM sent s LEFT JOIN messages m ON m.task_id=s.task_id AND m.thread_id=s.thread_id
                     AND m.kind='succeeded' AND m.actor=s.recipient AND m.target=s.sender
                     AND m.rowid>s.dispatch_seq
        GROUP BY s.task_id ORDER BY s.dispatch_seq DESC
    """, scopes)
    routes = {}
    for row in rows:
        key = (row["thread_id"], row["sender"], row["recipient"])
        if key not in routes:
            routes[key] = {
                "thread_id": key[0], "sender": key[1], "recipient": key[2], "sent": 0, "answered": 0,
                "last_task_id": row["task_id"], "last_sent_at": row["sent_at"],
                "last_answer_task_id": None, "last_answer_at": None,
            }
        route = routes[key]
        route["sent"] += 1
        answered_at = row["answered_at"]
        if answered_at:
            route["answered"] += 1
            if not route["last_answer_at"] or answered_at > route["last_answer_at"]:
                route["last_answer_at"] = answered_at
                route["last_answer_task_id"] = row["task_id"]
    return list(routes.values())


def check_order(store, db, owner, data):
    authorize(store, owner)
    if set(data) != {"thread_id", "target", "question", "key"}:
        raise Fault(400, "请选择原帖、成员，并填写一项只读问题")
    thread = store._thread(db, owner, string(data, "thread_id", limit=128))
    target = string(data, "target", limit=128)
    if thread["scope"] not in targets(store, db, owner).get(target, []):
        raise Fault(403, "该成员没有在此项目接收新问题的授权")
    string(data, "question", limit=4000)
    return thread, target


def dispatch(store, db, actor, data):
    thread, target = check_order(store, db, actor, data)
    local = copy(store)
    if not store.identities.get(target, {}).get("token_hash"):
        local.identities = {**store.identities, target: paired_identity(thread["scope"])}
    result = local._start_task(db, actor, thread, {
        "target": target, "mode": "question", "goal": data["question"], "hint": "",
        "action": "inspect", "acceptance": "请在原帖回复结论和依据。", "version": "mobile-question-v1"})
    return {**result, "thread_id": thread["id"]}
