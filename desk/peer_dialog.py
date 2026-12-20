"""An owner's invitation for one paired member to ask one other member in one thread."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import time

from . import handoff_events, peer_handoff, peer_links
from .public_text import PRIVATE_MATERIAL
from .store import Fault, as_json, string, timestamp, uid


SCHEMA = """
CREATE TABLE IF NOT EXISTS peer_dialogs(
    id TEXT PRIMARY KEY, thread TEXT NOT NULL REFERENCES threads(id), lead TEXT NOT NULL, peer TEXT NOT NULL,
    lead_admission TEXT NOT NULL, peer_admission TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    hint TEXT NOT NULL DEFAULT 'relay-sample',
    UNIQUE(thread,lead,peer,lead_admission,peer_admission));
CREATE TABLE IF NOT EXISTS paired_leases(
    task TEXT PRIMARY KEY REFERENCES tasks(id), admission TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS peer_questions(
    task TEXT PRIMARY KEY REFERENCES tasks(id), dialog TEXT NOT NULL REFERENCES peer_dialogs(id),
    request_key TEXT NOT NULL, body TEXT NOT NULL, previous TEXT, followups_used INTEGER NOT NULL,
    UNIQUE(dialog,request_key), UNIQUE(dialog,previous));
"""

# Reissuing a revoked admission must never re-enable an older relationship.
ACTIVE = """SELECT d.* FROM peer_dialogs d
    JOIN threads p ON p.id=d.thread
    JOIN pairing.grants a ON a.actor=d.lead AND a.admission=d.lead_admission AND a.scope=p.scope
    JOIN pairing.grants b ON b.actor=d.peer AND b.admission=d.peer_admission AND b.scope=p.scope
    WHERE d.enabled=1 AND a.revoked=0 AND b.revoked=0 AND a.follow_after IS NOT NULL AND b.follow_after IS NOT NULL
        AND a.device_until>relay_now() AND b.device_until>relay_now()"""


def prepare(store):
    with closing(store._connect()) as db, db:
        db.executescript(SCHEMA + peer_handoff.SCHEMA + peer_links.SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        if "hint" not in {row[1] for row in db.execute("PRAGMA table_info(peer_dialogs)")}:
            db.execute("ALTER TABLE peer_dialogs ADD COLUMN hint TEXT NOT NULL DEFAULT 'relay-sample'")


def attach(db, registry):
    db.create_function("relay_now", 0, time.time)
    db.execute("ATTACH DATABASE ? AS pairing", (str(registry.path),))


def guard_bound(store, db, grant, method, path):
    """Both device generations must still authorize a peer question when the reply commits."""
    current = db.execute("""SELECT 1 FROM pairing.grants WHERE actor=? AND task=? AND access_hash=?
        AND access_until>relay_now() AND device_until>relay_now() AND revoked=0""",
                         (grant["actor"], grant["task"], grant["access_hash"])).fetchone()
    if not current:
        raise Fault(401, "设备凭据已失效")
    if grant.get("mandate_id"):
        from .mandate import gate
        gate(db, grant)
    tid = grant["task"]
    if method == "POST" and path.endswith(("/renew", "/events")):
        issued = db.execute("SELECT admission FROM paired_leases WHERE task=?", (tid,)).fetchone()
        if issued and issued[0] != grant["admission"]:
            raise Fault(403, "旧授权的租约已失效，请用当前设备重新领取")
        if not issued:
            # An in-flight pre-upgrade lease can continue only when its last authenticated
            # claim demonstrably followed the owner's latest issuance for this member.
            legacy = db.execute("""SELECT m.at,
                (SELECT MAX(at) FROM pairing.audit WHERE actor=? AND operation IN ('issue','issue-follow-owner'))
                FROM messages m WHERE m.task_id=? AND m.actor=? AND m.kind='accepted'
                ORDER BY m.rowid DESC LIMIT 1""", (grant["actor"], tid, grant["actor"])).fetchone()
            if legacy and (legacy[1] is None or datetime.fromisoformat(legacy[0]).timestamp() < legacy[1]):
                raise Fault(403, "旧租约的签发记录不匹配，请用当前设备重新领取")
            if legacy:
                db.execute("INSERT INTO paired_leases VALUES(?,?)", (tid, grant["admission"]))
    question = db.execute("SELECT dialog FROM peer_questions WHERE task=?", (tid,)).fetchone()
    active_sql = ACTIVE
    if not question:
        question = db.execute("SELECT link FROM peer_link_items WHERE task=?", (tid,)).fetchone()
        active_sql = peer_links.ACTIVE
    if not question or db.execute(f"SELECT 1 FROM ({active_sql}) WHERE id=?", (question[0],)).fetchone():
        return
    row = db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()
    status = row["status"]
    if status not in {"failed", "succeeded", "revoked", "revoked_in_flight"}:
        status = "failed"
        db.execute("UPDATE tasks SET status=?,finished_at=?,lease=NULL,lease_end=NULL WHERE id=?",
                   (status, timestamp(), tid))
        store._message(db, grant["thread"], status, "relay", "该问题的成员授权已结束。", task=tid)
    if method == "GET" and path == "/api/threads/" + grant["thread"]:
        # A surviving watcher needs only the terminal state to advance to its next assignment.
        return {"id": grant["thread"], "tasks": [{"id": tid, "thread_id": grant["thread"],
                "scope": grant["scope"], "target": grant["actor"], "status": status}], "messages": []}
    db.commit()  # Persist the withdrawal even when rejecting a late write.
    raise Fault(401, "此题的邀请已结束，请刷新设备任务")


def allow(store, registry, thread, lead, peer, hint="relay-sample"):
    hint = string({"hint": hint}, "hint", limit=200)
    if PRIVATE_MATERIAL.search(hint):
        raise Fault(400, "请使用可以在原帖共享的项目别名")
    prepare(store)
    with closing(store._connect()) as db, db:
        attach(db, registry)
        db.execute("BEGIN IMMEDIATE")
        post = db.execute("SELECT * FROM threads WHERE id=?", (thread,)).fetchone()
        if not post or post["actor"] != store.owner_id or lead == peer:
            raise Fault(400, "需要机主已建立的原帖和两位不同的成员")
        rows = db.execute("""SELECT actor,admission FROM pairing.grants WHERE actor IN (?,?) AND scope=?
            AND revoked=0 AND follow_after IS NOT NULL AND device_until>relay_now()""", (lead, peer, post["scope"]))
        admissions = dict(rows)
        if set(admissions) != {lead, peer}:
            raise Fault(403, "双方须先取得同一项目内有效的配对授权")
        values = (thread, lead, peer, admissions[lead], admissions[peer])
        db.execute("""INSERT INTO peer_dialogs(id,thread,lead,peer,lead_admission,peer_admission,hint) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(thread,lead,peer,lead_admission,peer_admission) DO UPDATE SET enabled=1,hint=excluded.hint""",
                   (uid(), *values, hint))
        return db.execute("SELECT id FROM peer_dialogs WHERE thread=? AND lead=? AND peer=? AND lead_admission=? AND peer_admission=?",
                          values).fetchone()[0]


def statement(db, dialog, task):
    result = db.execute("""SELECT t.id AS task,t.goal AS question,t.status,q.previous,q.followups_used,
        m.text AS answer,m.id AS receipt FROM peer_questions q JOIN tasks t ON q.task=t.id
        LEFT JOIN messages m ON m.task_id=t.id AND m.kind='succeeded' AND m.actor=t.target
        WHERE q.dialog=? AND q.task=?""", (dialog, task)).fetchone()
    if not result:
        raise Fault(404, "该邀请里没有这条问题")
    return dict(result)


def close(store, dialog):
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("UPDATE peer_dialogs SET enabled=0 WHERE id=?", (dialog,)).rowcount:
            raise Fault(404, "邀请不存在")
        pending = db.execute("""SELECT t.* FROM peer_questions q JOIN tasks t ON t.id=q.task
            WHERE q.dialog=? AND t.status NOT IN ('succeeded','failed','revoked','revoked_in_flight')""", (dialog,)).fetchall()
        for row in pending:
            db.execute("UPDATE tasks SET status='failed',finished_at=?,lease=NULL,lease_end=NULL WHERE id=?",
                       (timestamp(), row["id"]))
            store._message(db, row["thread_id"], "failed", "relay", "机主已结束这份对话邀请。",
                           task=row["id"], target=row["actor"])


def ask(store, db, route, data, ingress):
    if set(data) - {"dialog", "text", "key", "previous"}:
        raise Fault(400, "邀请只接受问题、上一条任务和重试标识")
    text = string(data, "text", limit=4000)
    key = string(data, "key", limit=160)
    previous = string(data, "previous", required=False, limit=128) or None
    if PRIVATE_MATERIAL.search(text):
        raise Fault(400, "请仅提交可发到共享原帖的正文")
    did, thread = route["id"], route["thread"]
    payload = as_json([text, previous])
    old = db.execute("SELECT task,body FROM peer_questions WHERE dialog=? AND request_key=?", (did, key)).fetchone()
    if old:
        if old["body"] != payload:
            raise Fault(409, "同一重试标识对应另一条提问")
        return statement(db, did, old["task"])
    count = db.execute("SELECT count(*) FROM tasks WHERE thread_id=?", (thread,)).fetchone()[0]
    if count >= store.max_tasks:
        raise Fault(409, "本帖已达到任务数上限")
    context, parent, used = "", None, 0
    if previous:
        prior = statement(db, did, previous)
        if prior["status"] != "succeeded" or not prior["receipt"] or prior["followups_used"] >= 2:
            raise Fault(409, "追问需要上一条真实答复，且每组最多追加两次")
        if db.execute("SELECT 1 FROM peer_questions WHERE dialog=? AND previous=?", (did, previous)).fetchone():
            raise Fault(409, "上一条答复已有追问")
        context = as_json({"上次问题": prior["question"], "对方原文": prior["answer"]})
        parent, used = prior["receipt"], prior["followups_used"] + 1
    task = uid()
    db.execute("""INSERT INTO tasks(id,thread_id,actor,target,goal,hint,context,acceptance,action,version,depth,
        parent_id,status,enqueued_at) VALUES(?,?,?,?,?,?,?,'在原帖用自己的身份回答','inspect','peer-v1',
        1,?,'queued',?)""", (task, thread, route["lead"], route["peer"], text, route["hint"], context, parent, timestamp()))
    db.execute("INSERT INTO discussion_steps(task_id,root_id,stage) VALUES(?,?,'direct')", (task, task))
    db.execute("INSERT INTO peer_questions VALUES(?,?,?,?,?,?)", (task, did, key, payload, previous, used))
    store._message(db, thread, "dispatch", route["lead"], text, target=route["peer"], task=task,
                   parent=parent, ingress=ingress)
    return statement(db, did, task)


def handle(store, registry, grant, method, path, data, ingress):
    with closing(store._connect()) as db, db:
        attach(db, registry)
        db.execute("BEGIN IMMEDIATE" if method == "POST" else "BEGIN")
        actor = grant["actor"]
        current = db.execute("""SELECT 1 FROM pairing.grants WHERE actor=? AND access_hash=? AND revoked=0
            AND access_until>relay_now() AND device_until>relay_now()""", (actor, grant["access_hash"])).fetchone()
        if not current:
            raise Fault(401, "设备凭据已失效")
        if method == "POST" and path in {"/api/pair/dialogs/handoff-post", "/api/pair/dialogs/handoff-read"}:
            result = peer_handoff.handle(store, db, grant, path, data, ingress)
            if path.endswith("/handoff-post"):
                db.commit()
                handoff_events.notify(Path(store.db_path).parent, result["target"], actor, result["thread"])
            return result
        active = f"SELECT * FROM ({ACTIVE}) WHERE lead=?"
        if method == "GET" and path == "/api/pair/dialogs" and not data:
            routes = db.execute(active + " ORDER BY thread,peer", (actor,))
            return {"dialogs": [{k: r[k] for k in ("id", "thread", "peer")} for r in routes]}
        if method != "POST" or path not in {"/api/pair/dialogs/ask", "/api/pair/dialogs/read"}:
            raise Fault(404, "未知的成员对话接口")
        route = db.execute(active + " AND id=?", (actor, string(data, "dialog", limit=128))).fetchone()
        if not route:
            raise Fault(403, "该成员没有当前原帖和接收者的有效邀请")
        if path.endswith("/read"):
            if set(data) != {"dialog", "task"}:
                raise Fault(400, "请提供邀请和问题标识")
            return statement(db, route["id"], string(data, "task", limit=128))
        return ask(store, db, route, data, ingress)
