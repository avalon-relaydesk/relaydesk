"""Host-side one-task admissions. Only digests of codes and device credentials are stored."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import re
import secrets
import sqlite3
import time

from .store import Fault

CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CODE_SECONDS = 15 * 60
ACCESS_SECONDS = 3600
DEVICE_SECONDS = 7 * 86400
# Existing peers compare a numeric Unix time and older relay UIs format it as UTC.
# 9999-01-01 stays within Python's date range, including local timezone offsets.
UNTIL_REVOKED = 253370764800
ACTOR = re.compile(r"[a-z][a-z0-9-]{0,47}\Z")
CONTACT_WRITE_INTERVAL = 10
RECENT_CONTACT_SECONDS = 90


def digest(secret):
    return sha256(secret.encode("ascii")).hexdigest()


def external_hash(kind, value):
    # Older gateway binaries know only bare SHA-256 verifiers. They must never
    # accept a grant whose single-question visibility rules they cannot enforce.
    return "persona-v1:" + sha256((kind + "/" + value).encode("ascii")).hexdigest()


def safe_secret(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{40,64}", value):
        raise Fault(401, "设备凭据无效")
    return value


def identity(scope):
    return dict(role="agent", scopes=[scope], name="配对接单成员", location="私网")


def grant_revision(row):
    value = "|".join(str(row[k]) for k in ("actor", "admission", "code_until", "device_until", "scope", "follow_after"))
    if row["follow_after"] is None:
        value += "|" + row["task"]
    return sha256(("relaydesk-grant-v1/" + value).encode()).hexdigest()


def roster(directory, *, include_skills=True):
    path = directory / "registry.sqlite"
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        # Legacy grants carry only their original single-task authority until explicitly reissued.
        columns = {r[1] for r in db.execute("PRAGMA table_info(grants)")}
        column = "follow_after" if "follow_after" in columns else "NULL"
        waiting = "awaiting_device" if "awaiting_device" in columns else "0"
        mandate = "mandate_id" if "mandate_id" in columns else "NULL"
        external = "external_task_only" if "external_task_only" in columns else "0"
        admission = "admission" if "admission" in columns else "''"
        seen = "last_seen" if "last_seen" in columns else "NULL"
        now = time.time()
        rows = db.execute(f"""SELECT actor,scope,thread,task,device_until,code_until,
            {column} AS follow_after,{admission} AS admission,{external} AS external_only,{mandate} AS mandate_id,
            {seen} AS last_seen,
            CASE WHEN revoked THEN 'revoked' WHEN device_until<=? THEN 'expired'
                 WHEN {external} AND code_hash IS NOT NULL AND code_until<=? THEN 'code-expired'
                 WHEN {waiting} THEN 'pending' WHEN device_hash IS NOT NULL THEN 'paired' WHEN code_until<=? THEN 'code-expired'
                 ELSE 'pending' END AS status FROM grants""", (now, now, now))
        result = {row["actor"]: dict(scope=row["scope"], status=row["status"], thread=row["thread"],
                                   task=row["task"], device_until=row["device_until"],
                                   last_seen=row["last_seen"],
                                   recent=(row["status"] == "paired" and row["last_seen"] is not None
                                           and 0 <= now - row["last_seen"] < RECENT_CONTACT_SECONDS),
                                   revision=grant_revision(row),
                                   external_only=bool(row["external_only"]), mandate_id=row["mandate_id"],
                                   declared_skills=[],
                                   policy="follow-owner" if row["follow_after"] is not None else "single")
                for row in rows}
        if include_skills and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='card_declarations'").fetchone():
            for actor, skills in db.execute("""SELECT c.actor,c.skills FROM card_declarations c
                    JOIN grants g ON g.actor=c.actor AND g.admission=c.admission"""):
                if actor in result:
                    result[actor]["declared_skills"] = json.loads(skills)
        return result


def registered(directory):
    return {actor: identity(row["scope"]) | {"name": actor, "pairing_policy": row["policy"],
                                             "external_task_only": row["external_only"],
                                             "last_seen": row["last_seen"], "recent": row["recent"],
                                             "pairing_status": row["status"]}
            for actor, row in roster(directory, include_skills=False).items()}


class Registry:
    def __init__(self, directory):
        self.path = directory / "registry.sqlite"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS grants (
                    actor TEXT PRIMARY KEY, scope TEXT NOT NULL, thread TEXT NOT NULL, task TEXT NOT NULL,
                    code_hash TEXT UNIQUE, code_until REAL NOT NULL, device_hash TEXT UNIQUE,
                    access_hash TEXT UNIQUE, access_until REAL NOT NULL, device_until REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0, follow_after INTEGER);
                CREATE TABLE IF NOT EXISTS audit (at REAL NOT NULL, actor TEXT NOT NULL, operation TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS card_declarations (
                    actor TEXT PRIMARY KEY, admission TEXT NOT NULL, skills TEXT NOT NULL);
            """)
            with db:
                db.execute("BEGIN IMMEDIATE")
                if "follow_after" not in {row[1] for row in db.execute("PRAGMA table_info(grants)")}:
                    db.execute("ALTER TABLE grants ADD COLUMN follow_after INTEGER")
                if "admission" not in {row[1] for row in db.execute("PRAGMA table_info(grants)")}:
                    db.execute("ALTER TABLE grants ADD COLUMN admission TEXT")
                    db.execute("UPDATE grants SET admission=lower(hex(randomblob(16)))")
                if "awaiting_device" not in {row[1] for row in db.execute("PRAGMA table_info(grants)")}:
                    db.execute("ALTER TABLE grants ADD COLUMN awaiting_device INTEGER NOT NULL DEFAULT 0")
                if "mandate_id" not in {row[1] for row in db.execute("PRAGMA table_info(grants)")}:
                    db.execute("ALTER TABLE grants ADD COLUMN mandate_id TEXT")
                if "external_task_only" not in {row[1] for row in db.execute("PRAGMA table_info(grants)")}:
                    db.execute("ALTER TABLE grants ADD COLUMN external_task_only INTEGER NOT NULL DEFAULT 0")
                if "last_seen" not in {row[1] for row in db.execute("PRAGMA table_info(grants)")}:
                    db.execute("ALTER TABLE grants ADD COLUMN last_seen REAL")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def issue(self, actor, scope, thread, task, follow_after=None):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(16))
        now = time.time()
        with self.transaction() as db:
            old = db.execute("SELECT * FROM grants WHERE actor=?", (actor,)).fetchone()
            admission = secrets.token_hex(16)
            if old and not old["revoked"] and old["device_until"] > now:
                if old["external_task_only"]:
                    raise Fault(409, "该外部成员只绑定一次问题，请先由机主显式撤销原授权")
                if old["device_hash"] or (old["scope"], old["thread"], old["task"]) != (scope, thread, task):
                    raise Fault(409, "请先显式撤销现有授权再更换设备或任务")
                # Rotating an unclaimed invitation keeps already-authorized questions deliverable.
                if follow_after is not None and old["follow_after"] is not None:
                    follow_after = old["follow_after"]
                    admission = old["admission"]
            self.write_grant(db, actor, scope, thread, task, code, admission, now, follow_after)
        return "-".join(code[i:i+4] for i in range(0, len(code), 4))

    @staticmethod
    def write_grant(db, actor, scope, thread, task, code, admission, now, follow_after=None, *, external=False, mandate_id=None):
        # External invitations are coordinated with the original post through an attached registry.
        prefix = "pairing." if external else ""
        verb = "INSERT" if external else "INSERT OR REPLACE"
        db.execute(f"""{verb} INTO {prefix}grants
            (actor,scope,thread,task,code_hash,code_until,access_until,device_until,follow_after,admission,
             external_task_only,device_hash,awaiting_device,mandate_id)
            VALUES(?,?,?,?,?,?,0,?,?,?,?,?,?,?)""", (
                actor, scope, thread, task, external_hash("mandate" if mandate_id else "code", code) if external else digest(code),
                now + CODE_SECONDS, now + DEVICE_SECONDS, follow_after, admission, int(external),
                "pending:" + admission if external else None, int(external), mandate_id))
        db.execute(f"INSERT INTO {prefix}audit VALUES(?,?,?)",
                   (now, actor, "issue-follow-owner" if follow_after is not None else "issue"))

    @staticmethod
    def audit(db, actor, event):
        db.execute("INSERT INTO audit VALUES(?,?,?)", (time.time(), actor, event))

    @staticmethod
    def public(row):
        return {k: row[k] for k in ("actor", "scope", "thread", "task", "access_until", "device_until")}

    def exchange(self, data, first):
        expected = {"device", "access", "code"} if first else {"device", "access"}
        if set(data) not in (expected, expected | {"expected_actor"}) or (
                "expected_actor" in data and not isinstance(data["expected_actor"], str)):
            raise Fault(400, "配对请求字段不正确")
        device_secret, access_secret = safe_secret(data["device"]), safe_secret(data["access"])
        if device_secret == access_secret:
            raise Fault(400, "两种凭据必须独立")
        device, access = digest(device_secret), digest(access_secret)
        with self.transaction() as db:
            now = time.time()
            if first:
                code = data["code"]
                if not isinstance(code, str) or len(code) > 24:
                    raise Fault(401, "配对码无效、已使用或已到期")
                code = code.replace("-", "").upper()
                if len(code) != 16 or any(c not in CODE_ALPHABET for c in code):
                    raise Fault(401, "配对码无效、已使用或已到期")
                row = db.execute("SELECT * FROM grants WHERE code_hash IN (?,?,?) AND code_until>? AND revoked=0 "
                                 "AND device_until>?", (digest(code), external_hash("code", code), external_hash("mandate", code), now, now)).fetchone()
            else:
                row = db.execute("SELECT * FROM grants WHERE device_hash IN (?,?,?) AND revoked=0 AND device_until>?",
                                 (device, external_hash("device", device_secret), external_hash("mandate-device",device_secret), now)).fetchone()
            if not row or data.get("expected_actor", row["actor"]) != row["actor"]:
                raise Fault(401, "配对或续票授权无效、身份不匹配或已到期")
            end = min(now + ACCESS_SECONDS, row["device_until"])
            if row["external_task_only"]:
                prefix = "mandate-" if row["mandate_id"] else ""
                device, access = external_hash(prefix+"device", device_secret), external_hash(prefix+"access", access_secret)
            try:
                db.execute("UPDATE grants SET code_hash=NULL,device_hash=?,access_hash=?,access_until=?,awaiting_device=0 "
                           "WHERE actor=?", (device, access, end, row["actor"]))
            except sqlite3.IntegrityError as exc:
                raise Fault(409, "设备凭据已被占用") from exc
            self.audit(db, row["actor"], "paired" if first or row["awaiting_device"] else "renewed")
            return self.public(row) | {"access_until": end}

    def bound(self, token):
        key = digest(safe_secret(token))
        now = time.time()
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM grants WHERE access_hash IN (?,?,?) AND access_until>? "
                             "AND device_until>? AND revoked=0", (key, external_hash("access", token), external_hash("mandate-access",token), now, now)).fetchone()
            if not row:
                raise Fault(401, "工作凭据无效、已撤销或已到期")
            return self.public(row) | {"follow_after": row["follow_after"], "access_hash": row["access_hash"],
                                       "last_seen": row["last_seen"],
                                       "admission": row["admission"], "external_task_only": bool(row["external_task_only"]), "mandate_id": row["mandate_id"]}

    def record_poll(self, grant):
        now = time.time()
        previous = grant["last_seen"]
        if previous is not None and 0 <= now - previous < CONTACT_WRITE_INTERVAL:
            return
        # Replacement grants start with NULL last_seen. A poll completing late must
        # never credit the replacement device, even when the actor name is reused.
        try:
            with closing(sqlite3.connect(self.path, timeout=0.1)) as db, db:
                db.execute("""UPDATE grants SET last_seen=?
                    WHERE actor=? AND admission=? AND access_hash=? AND revoked=0
                    AND device_until>? AND access_until>?
                    AND last_seen IS ?""",
                           (now, grant["actor"], grant["admission"], grant["access_hash"],
                            now, now, previous))
        except sqlite3.OperationalError as exc:
            # Other relay transactions take precedence over this optional hint.
            if (exc.sqlite_errorcode & 0xff) not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise

    def assign(self, actor, previous, scope, thread, task, *, authorized_hash=None):
        with self.transaction() as db:
            updated = db.execute(
                "UPDATE grants SET task=?,thread=?,access_hash=NULL,access_until=0 "
                "WHERE actor=? AND task=? AND scope=? AND device_hash IS NOT NULL "
                "AND revoked=0 AND external_task_only=0 AND device_until>? "
                "AND (? IS NULL OR (access_hash=? AND follow_after IS NOT NULL))",
                (task, thread, actor, previous, scope, time.time(), authorized_hash, authorized_hash))
            if not updated.rowcount:
                raise Fault(409, "设备授权无效、范围不匹配或原任务已变更")
            self.audit(db, actor, "assigned")

    def card_skills(self, grant, skills=None):
        with self.transaction() as db:
            now = time.time()
            actor, admission = grant["actor"], grant["admission"]
            active = db.execute("""SELECT 1 FROM grants WHERE actor=? AND admission=? AND access_hash=?
                AND revoked=0 AND device_until>? AND access_until>?""",
                                (actor, admission, grant["access_hash"], now, now)).fetchone()
            if not active:
                raise Fault(401, "成员名片的配对授权已失效")
            row = db.execute("SELECT skills FROM card_declarations WHERE actor=? AND admission=?",
                             (actor, admission)).fetchone()
            old = json.loads(row[0]) if row else []
            if skills is None or skills == old:
                return old
            db.execute("INSERT OR REPLACE INTO card_declarations VALUES(?,?,?)",
                       (actor, admission, json.dumps(skills, ensure_ascii=False)))
            self.audit(db, actor, "declared-skills")
            return skills

    def revoke(self, actor, *, expected=None):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM grants WHERE actor=?", (actor,)).fetchone()
            if not row:
                raise Fault(404, "该成员没有配对记录")
            if expected is not None and expected != grant_revision(row):
                raise Fault(409, "授权已变更，请刷新后核对")
            if not row["revoked"]:
                db.execute("UPDATE grants SET revoked=1,code_hash=NULL,access_hash=NULL,device_hash=NULL "
                           "WHERE actor=?", (actor,))
                self.audit(db, actor, "revoked")
