"""Explicit reciprocal authority for two paired members on a single original thread."""
from contextlib import closing
from copy import copy
import json
from pathlib import Path
import threading
import time

from .pair_registry import Registry, identity
from .public_text import PRIVATE_MATERIAL
from .store import Fault, as_json, string, timestamp, uid


SCHEMA = """
CREATE TABLE IF NOT EXISTS peer_links(
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id), first TEXT NOT NULL, second TEXT NOT NULL,
    admission_a TEXT NOT NULL, admission_b TEXT NOT NULL, created_at TEXT NOT NULL,
    expires REAL NOT NULL, closed_at TEXT, request_key TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS peer_links_post ON peer_links(thread_id,first,second);
CREATE TABLE IF NOT EXISTS peer_link_items(
    id TEXT PRIMARY KEY REFERENCES messages(id), link TEXT NOT NULL REFERENCES peer_links(id),
    task TEXT UNIQUE REFERENCES tasks(id));
CREATE INDEX IF NOT EXISTS peer_link_feed ON peer_link_items(link);
CREATE TABLE IF NOT EXISTS peer_link_requests(
    link TEXT NOT NULL, actor TEXT NOT NULL, request_key TEXT NOT NULL, body TEXT NOT NULL, result TEXT NOT NULL,
    PRIMARY KEY(link,actor,request_key));
CREATE TABLE IF NOT EXISTS peer_link_issues(
    request_key TEXT PRIMARY KEY, link TEXT NOT NULL REFERENCES peer_links(id));
CREATE TABLE IF NOT EXISTS peer_link_claims(
    task TEXT PRIMARY KEY, request_key TEXT NOT NULL, lease TEXT NOT NULL);
"""

ELIGIBLE = """SELECT * FROM pairing.grants
 WHERE revoked=0 AND follow_after IS NOT NULL AND device_until>relay_now() AND device_hash IS NOT NULL
 AND awaiting_device=0 AND external_task_only=0 AND mandate_id IS NULL"""

ACTIVE = f"""SELECT l.* FROM peer_links l JOIN threads t ON t.id=l.thread_id
 JOIN ({ELIGIBLE}) a ON a.actor=l.first AND a.admission=l.admission_a AND a.scope=t.scope
 JOIN ({ELIGIBLE}) b ON b.actor=l.second AND b.admission=l.admission_b AND b.scope=t.scope
 WHERE l.closed_at IS NULL AND l.expires>relay_now()"""

THREAD_ITEMS = """SELECT m.rowid AS seq,m.id,m.thread_id,m.actor,m.target,m.kind,m.text,m.task_id,m.parent_id,m.at
 FROM messages m WHERE (m.id IN (SELECT id FROM peer_link_items WHERE link=:link)
 OR m.task_id IN (SELECT task FROM peer_link_items WHERE link=:link AND task IS NOT NULL))
 AND m.kind IN ('peer_chat','dispatch','accepted','running','succeeded','failed')"""


_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple] = set()
_REGISTRY_CACHE: dict[tuple, Registry] = {}


def _peer_links_db_key(store):
    raw = str(getattr(store, "db_path", ":memory:"))
    if raw == ":memory:" or raw.startswith("file::memory:"):
        return ("mem", id(store))
    try:
        resolved = Path(raw).resolve()
        st = resolved.stat()
        if st.st_size <= 0:
            return None
        return ("file", str(resolved), int(st.st_dev), int(st.st_ino), int(st.st_ctime_ns))
    except OSError:
        return None


def _cached_registry(directory: Path) -> Registry:
    reg_file = Path(directory) / "registry.sqlite"
    try:
        st = reg_file.resolve().stat()
        key = (str(reg_file.resolve()), int(st.st_dev), int(st.st_ino), int(st.st_ctime_ns))
    except OSError:
        return Registry(directory)
    with _INIT_LOCK:
        cached = _REGISTRY_CACHE.get(key)
        if cached is not None:
            return cached
        reg = Registry(directory)
        if len(_REGISTRY_CACHE) > 64:
            _REGISTRY_CACHE.clear()
        _REGISTRY_CACHE[key] = reg
        return reg


def setup(store):
    key = _peer_links_db_key(store)
    if key is not None:
        with _INIT_LOCK:
            if key in _INITIALIZED_DBS:
                return
    with _INIT_LOCK:
        key = _peer_links_db_key(store)
        if key is not None and key in _INITIALIZED_DBS:
            return
        with closing(store._connect()) as db:
            db.executescript(SCHEMA)
        final_key = _peer_links_db_key(store)
        if final_key is not None:
            _INITIALIZED_DBS.add(final_key)


def close_jobs(store, db, link):
    for task, post, issuer in db.execute("""SELECT t.id,t.thread_id,t.actor FROM peer_link_items i JOIN tasks t
            ON t.id=i.task WHERE i.link=? AND t.status NOT IN ('succeeded','failed')""", (link,)).fetchall():
        db.execute("UPDATE tasks SET status='failed',finished_at=?,lease=NULL,lease_end=NULL WHERE id=?",
                   (timestamp(), task))
        store._message(db, post, "failed", "relay", "双方的原帖互通授权已结束。", task=task, target=issuer)


def summary(db, row):
    active = bool(db.execute(f"SELECT 1 FROM ({ACTIVE}) WHERE id=?", (row["id"],)).fetchone())
    pending, complete = db.execute("""SELECT count(*) FILTER (WHERE t.status NOT IN ('succeeded','failed')),
        count(*) FILTER (WHERE t.status='succeeded') FROM peer_link_items i JOIN tasks t ON t.id=i.task
        WHERE i.link=?""", (row["id"],)).fetchone()
    return {k: row[k] for k in ("id","thread_id","first","second","created_at","closed_at")} | {
        "active": active, "expires_at": timestamp(row["expires"]), "pending": pending, "completed": complete}


def owner_request(server, actor, method, path, data):
    from .peer_dialog import attach
    store = server.store
    if server.worker_only or actor != store.owner_id or store.identities[actor].get("role") != "user":
        raise Fault(403, "只有机主能管理原帖互通授权")
    route = path.strip("/").split("/")
    directory = server.state / "pairing"
    if not (directory / "registry.sqlite").is_file():
        if method == "GET" and route == ["api", "peer-links"]:
            return {"links": [], "members": [], "member_scopes": {}}
        raise Fault(409, "尚未配置设备配对")
    setup(store)
    registry = _cached_registry(directory)
    with closing(store._connect()) as db, db:
        attach(db, registry)
        db.execute("BEGIN IMMEDIATE" if method == "POST" else "BEGIN")
        scopes = store.identities[actor]["scopes"]
        if method == "GET" and route == ["api", "peer-links"]:
            members = {r["actor"]: [r["scope"]] for r in db.execute(ELIGIBLE) if r["scope"] in scopes}
            rows = db.execute("""SELECT l.*,p.scope FROM peer_links l JOIN threads p ON p.id=l.thread_id
                WHERE p.actor=? ORDER BY l.rowid DESC""", (actor,))
            return {"members": sorted(members), "member_scopes": members,
                    "links": [summary(db, r) for r in rows if r["scope"] in scopes]}
        if method == "POST" and len(route) == 4 and route[:2] == ["api", "peer-links"] and route[3] == "close":
            if data.keys() - {"key"}:
                raise Fault(400, "收回只需要本份授权标识")
            row = db.execute("SELECT * FROM peer_links WHERE id=?", (route[2],)).fetchone()
            if not row or store._thread(db, actor, row["thread_id"])["actor"] != actor:
                raise Fault(404, "找不到本人的原帖互通授权")
            db.execute("UPDATE peer_links SET closed_at=COALESCE(closed_at,?) WHERE id=?", (timestamp(), row["id"]))
            close_jobs(store, db, row["id"])
            return {"id": row["id"], "active": False}
        if method != "POST" or route != ["api", "peer-links"]:
            raise Fault(404, "未知互通管理地址")
        if data.keys() - {"first","second","thread_id","key"}:
            raise Fault(400, "互通只接受原帖和两位指定成员")
        first, second = sorted(string(data, name, limit=48) for name in ("first", "second"))
        post = store._thread(db, actor, string(data, "thread_id", limit=128))
        if first == second or post["actor"] != actor:
            raise Fault(403, "请选择自己的原帖和两名不同的成员")
        key = string(data,"key",required=False,limit=160) or None
        if key:
            old = db.execute("""SELECT l.* FROM peer_links l WHERE request_key=? OR
                id=(SELECT link FROM peer_link_issues WHERE request_key=?)""", (key,key)).fetchone()
            if old:
                if (old["thread_id"],old["first"],old["second"]) != (post["id"],first,second):
                    raise Fault(409, "重复提交标识已用于其他授权")
                return summary(db, old)
        existing = db.execute(f"SELECT * FROM ({ACTIVE}) WHERE thread_id=? AND first=? AND second=?",
                              (post["id"],first,second)).fetchone()
        if existing:
            if key:
                db.execute("INSERT INTO peer_link_issues VALUES(?,?)", (key,existing["id"]))
            return summary(db, existing)
        grants = {r["actor"]: r for r in db.execute(f"SELECT * FROM ({ELIGIBLE}) WHERE actor IN (?,?) AND scope=?",
                                                    (first,second,post["scope"]))}
        if len(grants) != 2:
            raise Fault(403, "双方需要同项目、已兑领且有效的持续配对授权")
        lid = uid()
        db.execute("INSERT INTO peer_links VALUES(?,?,?,?,?,?,?,?,NULL,?)", (lid,post["id"],first,second,
                   grants[first]["admission"],grants[second]["admission"],timestamp(),
                   min(grants[first]["device_until"],grants[second]["device_until"]),key))
        return summary(db, db.execute("SELECT * FROM peer_links WHERE id=?", (lid,)).fetchone())


def inbox(db, link, actor, data):
    if data.keys() - {"after"} or type(data.get("after", 0)) is not int or not 0 <= data.get("after",0) < 2**63:
        raise Fault(400, "after 应为非负的原帖消息游标")
    after = data.get("after", 0)
    rows = db.execute(f"SELECT * FROM ({THREAD_ITEMS}) WHERE seq>:after ORDER BY seq LIMIT 101",
                      {"link":link, "after":after}).fetchall()
    pending = db.execute("""SELECT t.id AS task_id,t.goal,t.context,t.status,t.actor,t.target FROM peer_link_items i
        JOIN tasks t ON t.id=i.task WHERE i.link=? AND t.target=? AND t.status IN ('queued','accepted','running')
        ORDER BY t.rowid""",(link,actor))
    return {"messages":[dict(r) for r in rows[:100]], "after":rows[min(99,len(rows)-1)]["seq"] if rows else after,
            "has_more":len(rows)>100,"pending":[dict(r) for r in pending]}


def public_text(data):
    string(data, "text", limit=4000)
    if PRIVATE_MATERIAL.search(data["text"]):
        raise Fault(400, "请只发送可在本帖共享的正文")
    return data["text"]


def post_item(store, db, route, actor, peer, operation, data, ingress):
    if data.keys() - {"text","key","parent_id"}:
        raise Fault(400, "只接受正文、所属互通内的引用和重试标识")
    body = public_text(data)
    parent = string(data,"parent_id",required=False,limit=128) or None
    prior = None
    if parent:
        prior = db.execute(f"SELECT * FROM ({THREAD_ITEMS}) WHERE id=:parent",
                           {"link":route["id"],"parent":parent}).fetchone()
        if not prior:
            raise Fault(400, "引用必须来自这份互通中的可见消息")
    tid = None
    if operation == "dispatch":
        total = db.execute("SELECT COUNT(*) FROM tasks WHERE thread_id=?", (route["thread_id"],)).fetchone()[0]
        if total >= store.max_tasks:
            raise Fault(409, "本帖达到派单数量上限")
        tid = uid()
        context = as_json({"引用成员":prior["actor"],"引用正文":prior["text"]}) if prior else ""
        db.execute("""INSERT INTO tasks(id,thread_id,actor,target,goal,hint,context,acceptance,action,version,
            depth,parent_id,status,enqueued_at) VALUES(?,?,?,?,?,'',?,'在同一原帖用本人成员身份给出答复',
            'inspect','peer-link-v1',1,?,'queued',?)""", (tid,route["thread_id"],actor,peer,body,context,parent,timestamp()))
        db.execute("INSERT INTO discussion_steps(task_id,root_id,stage) VALUES(?,?,'direct')", (tid,tid))
    mid = store._message(db,route["thread_id"],"dispatch" if tid else "peer_chat",actor,body,target=peer,
                         task=tid,parent=parent,ingress=ingress)
    db.execute("INSERT INTO peer_link_items VALUES(?,?,?)",(mid,route["id"],tid))
    return {"id":mid,"thread_id":route["thread_id"],"task_id":tid,"status":"queued" if tid else "posted"}


def take(store, db, actor, task, key, ingress):
    prior = db.execute("SELECT * FROM peer_link_claims WHERE task=?", (task["id"],)).fetchone()
    if prior and prior["request_key"] == key and prior["lease"] == task["lease"] and task["status"] == "running":
        end = time.time() + store.lease_seconds
        db.execute("UPDATE tasks SET lease_end=? WHERE id=?", (end,task["id"]))
        return {"task_id":task["id"],"lease":prior["lease"],"expires_at":timestamp(end),"status":"running"}
    recoverable = (prior and task["status"] == "running" and task["lease"] == prior["lease"]
                   and task["lease_end"] <= time.time())
    if task["status"] != "queued" and not recoverable:
        raise Fault(409, "任务已由另一接单流程领取或已结束")
    claimed = store._claim(db,actor,ingress,{},task["id"],peer_direct=True)["task"]
    if not claimed:
        raise Fault(409, "此任务目前不可领取")
    lease = claimed["lease"]
    db.execute("""INSERT INTO peer_link_claims VALUES(?,?,?) ON CONFLICT(task)
        DO UPDATE SET request_key=excluded.request_key,lease=excluded.lease""", (task["id"],key,lease))
    store._event(db,actor,store._task(db,actor,task["id"]),{
        "lease":lease,"status":"running","text":"正在处理对方的只读请求。"},ingress)
    return {"task_id":task["id"],"lease":lease,"expires_at":claimed["expires_at"],"status":"running"}


def device_request(store, registry, grant, method, path, data, ingress):
    from .peer_dialog import attach
    parts = path.strip("/").split("/")
    actor = grant["actor"]
    with closing(store._connect()) as db, db:
        attach(db, registry)
        db.execute("BEGIN IMMEDIATE" if method == "POST" else "BEGIN")
        valid = db.execute(f"SELECT 1 FROM ({ELIGIBLE}) WHERE actor=? AND access_hash=? AND access_until>relay_now()",
                           (actor,grant["access_hash"])).fetchone()
        if not valid:
            raise Fault(403, "本设备没有可用于原帖互通的持续授权")
        visible = f"SELECT * FROM ({ACTIVE}) WHERE (first=:actor OR second=:actor)"
        if method == "GET" and parts == ["api","pair","links"]:
            rows = db.execute(visible + " ORDER BY thread_id,id",{"actor":actor})
            return {"links":[{"id":r["id"],"thread_id":r["thread_id"],
                              "peer":r["second"] if actor==r["first"] else r["first"]} for r in rows]}
        if method != "POST" or len(parts)!=5 or parts[:3] != ["api","pair","links"]:
            raise Fault(404, "未知互通接口")
        route = db.execute(visible+" AND id=:link",{"actor":actor,"link":parts[3]}).fetchone()
        if not route:
            raise Fault(403, "本成员无此原帖的有效双向授权")
        lid, op = route["id"], parts[4]
        peer = route["second"] if route["first"] == actor else route["first"]
        if op == "inbox":
            return inbox(db,lid,actor,data) | {"link_expires_at": timestamp(route["expires"])}
        if op not in {"message","dispatch","take","answer"}:
            raise Fault(404, "未知互通操作")
        key = string(data,"key",limit=160)
        payload = as_json([op,data])
        cached = db.execute("SELECT body,result FROM peer_link_requests WHERE link=? AND actor=? AND request_key=?",
                            (lid,actor,key)).fetchone()
        if cached:
            if cached["body"] != payload:
                raise Fault(409, "此重试标识已用于另一条发言或派单")
            if op != "take":
                return json.loads(cached["result"])
        if op in {"message","dispatch"}:
            result = post_item(store,db,route,actor,peer,op,data,ingress)
        else:
            allowed = {"task_id","key"} if op == "take" else {"task_id","key","text","lease"}
            if data.keys() - allowed:
                raise Fault(400, "接单与回执只能在指定任务中操作")
            tid = string(data,"task_id",limit=128)
            task = db.execute("""SELECT t.*,p.scope FROM tasks t JOIN threads p ON p.id=t.thread_id
                 JOIN peer_link_items i ON i.task=t.id WHERE i.link=? AND t.target=? AND t.id=?
                 AND t.action='inspect' AND t.version='peer-link-v1'""",(lid,actor,tid)).fetchone()
            if not task:
                raise Fault(403, "仅能处理本互通内派给自己的只读任务")
            scoped = copy(store)
            scoped.identities = {actor:identity(task["scope"]) | {"bound_task":{"id":tid,"thread_id":route["thread_id"]}}}
            if op == "take":
                if cached and cached["result"] and json.loads(cached["result"])["lease"] != task["lease"]:
                    raise Fault(409, "此前接单已由新租约取代")
                result = take(scoped,db,actor,task,key,ingress)
            else:
                text = public_text(data)
                lease = data.get("lease")
                if lease is None and task["status"] == "queued":
                    lease = take(scoped,db,actor,task,key,ingress)["lease"]
                own = db.execute("SELECT lease FROM peer_link_claims WHERE task=?", (tid,)).fetchone()
                if not isinstance(lease,str) or not own or lease != own["lease"]:
                    raise Fault(409, "请使用本次接单返回的租约。另一流程已接单时不能代为交付")
                result = scoped._event(db,actor,scoped._task(db,actor,tid),{"lease":lease,"status":"succeeded",
                                      "text":text},ingress) | {"thread_id":route["thread_id"],"task_id":tid}
        db.execute("INSERT OR IGNORE INTO peer_link_requests VALUES(?,?,?,?,?)",(lid,actor,key,payload,as_json(result)))
        return result
