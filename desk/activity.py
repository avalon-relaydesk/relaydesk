"""Paginated activity from the project threads visible to the signed-in user."""
from urllib.parse import parse_qs

from .store import Fault, MESSAGE_ACCESS, PRIVATE


def options(query):
    try:
        values = parse_qs(query, keep_blank_values=True, max_num_fields=2, strict_parsing=True)
        if values.keys() - {"before", "limit"} or any(len(v) != 1 for v in values.values()):
            raise ValueError
        limit = int(values.get("limit", ["50"])[0])
        before = values.get("before", [None])[0]
        if not 1 <= limit <= 100 or (before is not None and not 1 <= len(before) <= 128):
            raise ValueError
    except ValueError:
        raise Fault(400, "动态分页参数无效") from None
    return {"limit": limit, "before": before}


def page(db, identity, actor, data, owner):
    if identity["role"] != "user" or identity.get("bound_task"):
        raise Fault(403, "交流动态仅供已登录的用户查看")
    if identity.get("member_kind") == "collaborator" or not identity.get("scopes"):
        return {"events": [], "next_cursor": None}
    scopes = identity["scopes"]
    scope_slots = ",".join("?" for _ in scopes)
    private_slots = ",".join("?" for _ in PRIVATE)
    visible = (f" FROM messages m JOIN threads p ON p.id=m.thread_id WHERE p.scope IN ({scope_slots})"
               f" AND (m.kind NOT IN ({private_slots}) OR m.actor=? OR m.target=?)" + MESSAGE_ACCESS)
    params = [*scopes, *sorted(PRIVATE), actor, actor, actor, owner]
    before = data.get("before")
    if before is not None:
        anchor = db.execute("SELECT m.rowid" + visible + " AND m.id=?", (*params, before)).fetchone()
        if anchor is None:
            raise Fault(400, "动态分页起点无效，请刷新")
        visible += " AND m.rowid<?"
        params.append(anchor[0])
    limit = data.get("limit", 50)
    rows = db.execute(
        "SELECT m.id,m.thread_id,p.title AS thread_title,p.scope,m.actor,m.target,"
        "m.kind,m.text,m.at,m.task_id,m.parent_id" + visible + " ORDER BY m.rowid DESC LIMIT ?",
        (*params, limit + 1),
    ).fetchall()
    events = [dict(row) for row in rows[:limit]]
    return {"events": events, "next_cursor": events[-1]["id"] if len(rows) > limit else None}
