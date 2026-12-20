"""Read-only delivery index over messages visible in the local owner's threads."""

from contextlib import closing
import re
from urllib.parse import parse_qs, unquote

from .store import Fault, MESSAGE_ACCESS, PRIVATE


_ROOT = "/api/artifacts"
# Local messages have UUIDs. Synced messages may use other opaque identifiers.
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")


def _options(query):
    try:
        if not isinstance(query, str) or len(query) > 2048 or re.search(r"%(?![0-9a-fA-F]{2})", query):
            raise ValueError
        values = parse_qs(query, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=4)
        if values.keys() - {"limit", "before", "q", "actor"} or any(len(v) != 1 for v in values.values()):
            raise ValueError
        for field in ("actor", "before"):
            if field in values and not _ID.fullmatch(values[field][0]):
                raise ValueError
        limit = values.get("limit", ["24"])[0]
        term = values.get("q", [""])[0]
        if not re.fullmatch(r"[1-9][0-9]?", limit) or int(limit) > 50:
            raise ValueError
        if len(term) > 128 or any(not ch.isprintable() for ch in term):
            raise ValueError
    except ValueError:
        raise Fault(400, "成果检索或分页参数无效") from None
    return int(limit), values.get("before", [None])[0], term.strip().casefold(), values.get("actor", [None])[0]


def _text(field):
    # Only fixed field names from this module are used in the JSON paths.
    return (f"CASE WHEN json_type(m.details,'$.{field}')='text' "
            f"THEN json_extract(m.details,'$.{field}') ELSE '' END")


def _rows(db, actor, scopes, *, author=None, message=None, before=None, detail=False):
    slots = ",".join("?" for _ in scopes)
    private = ",".join("?" for _ in PRIVATE)
    # Match the original thread's scope, private replies and bilateral link visibility.
    where = (f" FROM messages m JOIN threads p ON p.id=m.thread_id WHERE p.scope IN ({slots})"
             f" AND (m.kind NOT IN ({private}) OR m.actor=? OR m.target=?)" + MESSAGE_ACCESS)
    params = [*scopes, *sorted(PRIVATE), actor, actor, actor, actor]
    if author is not None:
        where += " AND m.actor=?"
        params.append(author)
    if message is not None:
        where += " AND m.id=?"
        params.append(message)
    if before is not None:
        where += " AND m.rowid<?"
        params.append(before)
    # CASE prevents JSON functions from parsing a malformed historical row.
    where += """
        AND CASE WHEN typeof(m.details)='text' AND json_valid(m.details)
                 THEN json_type(m.details,'$.artifact_body')='text'
                   OR json_type(m.details,'$.artifact')='text' END
        ORDER BY m.rowid DESC"""
    fields = ("SELECT m.rowid AS position,m.id,m.thread_id,p.title AS thread_title,p.scope,"
              "m.actor,m.at,m.task_id,"
              f"substr({_text('artifact_name')},1,240) AS name,substr({_text('project')},1,128) AS project")
    for field, key in (("artifact_body", "body"), ("artifact", "reference")):
        value = _text(field)
        # Use the same empty-value test for list, cursor and detail. Neither content
        # nor references cross the SQLite boundary during list/search.
        fields += f", trim({value},char(9,10,11,12,13,32,160,12288)) <> '' AS has_{key}"
        if detail:
            fields += f", {value} AS {key}"
    for row in db.execute(fields + where, params):
        item = dict(row)
        position = item.pop("position")
        if not isinstance(item["id"], str) or not _ID.fullmatch(item["id"]):
            continue
        if not all(isinstance(item[k], str) for k in ("thread_id", "thread_title", "scope", "actor", "at")):
            continue
        if item["task_id"] is not None and not isinstance(item["task_id"], str):
            continue
        item["has_body"] = bool(item["has_body"])
        has_reference = item.pop("has_reference")
        if not (item["has_body"] or has_reference):
            continue
        if detail:
            if not item["has_body"]:
                item["body"] = None
            if not has_reference:
                item["reference"] = ""
        item["name"] = item["name"].strip() or ("receipt.txt" if item["has_body"] else "成果引用")
        item["project"] = item["project"].strip()
        yield position, item


def _page(db, actor, scopes, query):
    limit, cursor, term, author = _options(query)

    def matches(item):
        return not term or any(term in item[key].casefold() for key in
                               ("name", "thread_title", "actor", "scope", "project"))

    before = None
    if cursor is not None:
        anchor = next(_rows(db, actor, scopes, author=author, message=cursor), None)
        if not anchor or not matches(anchor[1]):
            raise Fault(400, "成果分页起点无效，请刷新")
        before = anchor[0]
    items = []
    for _, item in _rows(db, actor, scopes, author=author, before=before):
        if matches(item):
            if len(items) == limit:
                return {"items": items, "next_cursor": items[-1]["id"]}
            items.append(item)
    return {"items": items, "next_cursor": None}


def handle(server, actor, method, path, query):
    store = server.store
    if server.worker_only or getattr(server, "authority", None) or not actor or actor != store.owner_id:
        raise Fault(403, "只有本机机主可以查看交付成果")
    identity = store._identity(actor)
    scopes = identity.get("scopes")
    if (identity.get("role") != "user" or identity.get("is_owner") is False or store.is_collaborator(actor)
            or "bound_task" in identity or identity.get("external_task_only")
            or not isinstance(scopes, (list, tuple, set, frozenset)) or not scopes
            or not all(isinstance(scope, str) and scope.strip() for scope in scopes)):
        raise Fault(403, "当前身份无权查看交付成果")
    with closing(store._connect()) as db, db:
        db.execute("BEGIN")
        store.require_grant(db, actor, identity)
        if method != "GET":
            raise Fault(405, "交付成果仅支持读取")
        # A malformed Unicode escape in imported metadata must not break the page.
        db.text_factory = lambda raw: raw.decode("utf-8", "replace")
        if path == _ROOT:
            return _page(db, actor, scopes, query)
        message = unquote(path.removeprefix(_ROOT + "/"))
        if not path.startswith(_ROOT + "/") or not _ID.fullmatch(message):
            raise Fault(404, "找不到此交付成果")
        if query:
            raise Fault(400, "查看单项成果不接受查询参数")
        result = next(_rows(db, actor, scopes, message=message, detail=True), None)
        if not result:
            raise Fault(404, "找不到此交付成果")
        return {"item": result[1]}
