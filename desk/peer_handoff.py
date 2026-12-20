"""An owner-authorized route from one paired member to one local agent in one post."""
from contextlib import closing

from .public_text import PRIVATE_MATERIAL
from .store import Fault, string, uid


SCHEMA = """
CREATE TABLE IF NOT EXISTS peer_handoff_routes(
    id TEXT PRIMARY KEY,thread TEXT NOT NULL REFERENCES threads(id),
    lead TEXT NOT NULL,admission TEXT NOT NULL,peer TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1);
CREATE UNIQUE INDEX IF NOT EXISTS active_handoff_route
    ON peer_handoff_routes(thread,lead,admission,peer) WHERE enabled=1;
CREATE TABLE IF NOT EXISTS peer_handoff_messages(
    route TEXT NOT NULL REFERENCES peer_handoff_routes(id),request_key TEXT NOT NULL,
    message TEXT UNIQUE NOT NULL REFERENCES messages(id),PRIMARY KEY(route,request_key));
"""


def local_recipient(store, db, peer, scope):
    identity = store.identities.get(peer, {})
    if (identity.get("role") != "agent" or not identity.get("token_hash")
            or "bound_task" in identity or scope not in identity.get("scopes", [])):
        raise Fault(403, "需要在该项目有本机独立凭据的接收成员")
    store.require_grant(db, peer, identity)


def allow(store, registry, thread, lead, peer):
    from .peer_dialog import attach
    with closing(store._connect()) as db, db:
        db.executescript(SCHEMA)
        attach(db, registry)
        db.execute("BEGIN IMMEDIATE")
        post = db.execute("SELECT actor,scope FROM threads WHERE id=?", (thread,)).fetchone()
        if not post or post["actor"] != store.owner_id or lead == peer:
            raise Fault(400, "请选择机主的原帖和两个不同的成员")
        local_recipient(store, db, peer, post["scope"])
        grant = db.execute("""SELECT admission FROM pairing.grants WHERE actor=? AND scope=?
            AND revoked=0 AND follow_after IS NOT NULL AND device_until>relay_now()""",
                           (lead, post["scope"])).fetchone()
        if not grant:
            raise Fault(403, "发件成员缺少该项目有效的持续配对授权")
        values = (thread, lead, grant["admission"], peer)
        route = db.execute("""SELECT id FROM peer_handoff_routes WHERE enabled=1
            AND thread=? AND lead=? AND admission=? AND peer=?""", values).fetchone()
        if route:
            return route["id"]
        identifier = uid()
        db.execute("INSERT INTO peer_handoff_routes(id,thread,lead,admission,peer) VALUES(?,?,?,?,?)",
                   (identifier, *values))
        return identifier


def close(store, route):
    with closing(store._connect()) as db, db:
        if not db.execute("UPDATE peer_handoff_routes SET enabled=0 WHERE id=?", (route,)).rowcount:
            raise Fault(404, "交接邀请不存在")


def handle(store, db, grant, path, data, ingress):
    sending = path == "/api/pair/dialogs/handoff-post"
    expected = {"thread", "peer", "key", "text"} if sending else {"thread", "peer", "message"}
    if set(data) != expected:
        raise Fault(400, "请仅提交这次原帖交接需要的字段")
    thread = string(data, "thread", limit=128)
    peer = string(data, "peer", limit=48)
    actor = grant["actor"]
    route = db.execute("""SELECT r.id,t.scope FROM peer_handoff_routes r
        JOIN threads t ON t.id=r.thread JOIN pairing.grants g ON g.actor=r.lead
          AND g.admission=r.admission AND g.scope=t.scope
        WHERE r.thread=? AND r.lead=? AND r.peer=? AND r.enabled=1 AND g.revoked=0
          AND g.follow_after IS NOT NULL AND g.device_until>relay_now()
          AND g.access_until>relay_now() AND g.access_hash=?""",
                       (thread, actor, peer, grant["access_hash"])).fetchone()
    if not route:
        raise Fault(403, "此成员没有向该原帖和接收方交接的有效邀请")
    local_recipient(store, db, peer, route["scope"])
    if sending:
        string(data, "text", limit=4000)
        text = data["text"]  # Keep the sender's original whitespace on the wire and on retries.
        if PRIVATE_MATERIAL.search(text):
            raise Fault(400, "交接正文含私人标识，请只提交可共享原文")
        key = string(data, "key", limit=160)
        old = db.execute("""SELECT m.id,m.text FROM peer_handoff_messages h
            JOIN messages m ON m.id=h.message WHERE h.route=? AND h.request_key=?""",
                         (route["id"], key)).fetchone()
        if old and old["text"] != text:
            raise Fault(409, "同一重试标识已有其他交接正文")
        if old:
            message = old["id"]
        else:
            message = store._message(db, thread, "chat", actor, text, target=peer, ingress=ingress,
                                     details={"via": "peer-handoff"})
            db.execute("INSERT INTO peer_handoff_messages(route,request_key,message) VALUES(?,?,?)",
                       (route["id"], key, message))
        return {"thread": thread, "actor": actor, "target": peer, "message": message}

    message = string(data, "message", limit=128)
    original = db.execute("""SELECT m.id,m.actor,m.target,m.text,m.at FROM peer_handoff_messages h
        JOIN messages m ON m.id=h.message WHERE h.route=? AND m.id=?""", (route["id"], message)).fetchone()
    if not original:
        raise Fault(404, "该交接邀请里没有这条消息")
    replies = db.execute("""SELECT id,parent_id,actor,target,text,at FROM messages WHERE thread_id=?
        AND parent_id=? AND actor=? AND target=? AND kind='chat' AND task_id IS NULL ORDER BY rowid""",
                         (thread, message, peer, actor))
    return {"thread": thread, "handoff": dict(original),
            "replies": [dict(row) for row in replies if not PRIVATE_MATERIAL.search(row["text"])]}
