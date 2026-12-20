"""A personal or organizational principal delegates one original-post question to a proven device."""
from contextlib import closing
import secrets
import time

from .pair_registry import Registry, DEVICE_SECONDS
from .peer_dialog import attach
from .public_text import PRIVATE_MATERIAL
from .store import Fault, Store, string, timestamp, uid


SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_subjects(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, label TEXT NOT NULL, kind TEXT NOT NULL,
 public_key TEXT, is_owner INTEGER NOT NULL, UNIQUE(owner,public_key));
CREATE UNIQUE INDEX IF NOT EXISTS issuer_account ON relay_subjects(owner) WHERE is_owner=1;
CREATE TABLE IF NOT EXISTS relay_devices(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, label TEXT NOT NULL, public_key TEXT NOT NULL,
 UNIQUE(owner,public_key));
CREATE TABLE IF NOT EXISTS relay_mandates(
 id TEXT PRIMARY KEY, issuer TEXT NOT NULL REFERENCES relay_subjects(id), subject TEXT NOT NULL REFERENCES relay_subjects(id),
 device TEXT NOT NULL REFERENCES relay_devices(id), requested_thread TEXT NOT NULL REFERENCES threads(id), agent TEXT NOT NULL,
 task TEXT NOT NULL UNIQUE REFERENCES tasks(id), nonce TEXT NOT NULL, revision TEXT NOT NULL,
 admission TEXT NOT NULL UNIQUE, issued REAL NOT NULL, deadline REAL NOT NULL, proof_at TEXT,
 subject_signature TEXT, device_signature TEXT, revoked_at TEXT, revoked_by TEXT, revocation_id TEXT,
 signature_version INTEGER NOT NULL DEFAULT 2,
 acceptor_id TEXT, acceptance_status TEXT, accepted_by TEXT, accepted_at TEXT, acceptance_note TEXT);
"""


def _verifiable_receipt_for_task(db, task_id, task_row=None):
    row = db.execute("SELECT * FROM verifiable_receipts WHERE task_id=?", (task_id,)).fetchone()
    if not row:
        return None
    answer = None
    if row["message_id"]:
        msg = db.execute("SELECT text FROM messages WHERE id=?", (row["message_id"],)).fetchone()
        if msg:
            answer = msg["text"]
    if task_row is None:
        task_row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return Store.format_verifiable_receipt(row, task=task_row, answer=answer)


def _relay_signing_fields(state_dir):
    from .binding_proof import relay_public_key_info
    info = relay_public_key_info(state_dir, create=True)
    return {
        "relay_public_key": info["public_key"],
        "relay_public_key_fingerprint": info["fingerprint"],
        "relay_signing": info,
    }


def enroll(store, owner, data, *, device):
    expected = {"label", "public_key"} if device else {"label", "kind", "public_key", "is_owner"}
    if not device and data.get("is_owner") is True:
        expected = {"label", "is_owner", "kind"} | ({"public_key"} if "public_key" in data else set())
    if set(data) != expected:
        raise Fault(400, "登记字段不完整")
    label = string(data, "label", limit=80)
    if PRIVATE_MATERIAL.search(label) or not label.isprintable():
        raise Fault(400, "请使用便于识别的名称")
    is_owner = not device and data.get("is_owner")
    if not device and (type(is_owner) is not bool or data.get("kind") not in ("person", "organization")):
        raise Fault(400, "请选择个人或组织及是否由当前机主账号签发")
    key = data.get("public_key")
    if is_owner and key in (None, ""):
        key = None
    else:
        from .binding_proof import validate_public_key
        validate_public_key(key)
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        table = "relay_devices" if device else "relay_subjects"
        other = "relay_subjects" if device else "relay_devices"
        if key and db.execute(f"SELECT 1 FROM {other} WHERE owner=? AND public_key=?", (owner, key)).fetchone():
            raise Fault(409, "主体和设备必须使用独立的密钥")
        if is_owner:
            row = db.execute("SELECT * FROM relay_subjects WHERE owner=? AND is_owner=1", (owner,)).fetchone()
            if row and row["public_key"] is None and key:
                if row["label"] != label or row["kind"] != data["kind"]:
                    raise Fault(409, "请核对原签发主体后绑定公钥")
                if db.execute("SELECT 1 FROM relay_subjects WHERE owner=? AND public_key=?", (owner, key)).fetchone():
                    raise Fault(409, "这把主体公钥已绑定其他受托主体")
                db.execute("UPDATE relay_subjects SET public_key=? WHERE id=?", (key, row["id"]))
                return {"id": row["id"]}
            if row and row["public_key"] != key:
                raise Fault(409, "签发主体已有不同公钥记录")
            if not row and key and db.execute("SELECT 1 FROM relay_subjects WHERE owner=? AND public_key=?",
                                               (owner, key)).fetchone():
                raise Fault(409, "这把主体公钥已绑定其他受托主体")
        else:
            row = db.execute(f"SELECT * FROM {table} WHERE owner=? AND public_key IS ?", (owner, key)).fetchone()
        if row:
            if row["label"] != label or (not device and (row["kind"] != data["kind"] or bool(row["is_owner"]) != is_owner)):
                raise Fault(409, "同一账号或公钥已有其它登记，请核对原记录")
            return {"id": row["id"]}
        identifier = uid()
        if device:
            db.execute("INSERT INTO relay_devices VALUES(?,?,?,?)", (identifier, owner, label, key))
        else:
            db.execute("INSERT INTO relay_subjects VALUES(?,?,?,?,?,?)",
                       (identifier, owner, label, data["kind"], key, int(is_owner)))
        return {"id": identifier}


def choice(db, owner, target):
    issuer, subject, device = (target[k] for k in ("issuer_id", "subject_id", "device_id"))
    matches = db.execute("""SELECT 1 FROM relay_subjects i,relay_subjects s,relay_devices d
        WHERE i.id=? AND s.id=? AND d.id=? AND i.owner=? AND s.owner=i.owner AND d.owner=i.owner
        AND i.is_owner=1 AND s.public_key IS NOT NULL AND s.public_key<>d.public_key""",
                         (issuer, subject, device, owner)).fetchone()
    if not matches:
        raise Fault(403, "委托需要当前账号绑定的签发主体，以及分别登记公钥的受托主体和设备")


def bind(db, intent, selection):
    choice(db, intent["owner"], selection)
    row = db.execute("SELECT * FROM relay_mandates WHERE task=?", (intent["task"],)).fetchone()
    if row:
        if (row["issuer"], row["subject"], row["device"]) != tuple(
                selection[k] for k in ("issuer_id", "subject_id", "device_id")):
            raise Fault(409, "此问题已有不同委托")
        return row["id"]
    mid = intent["admission"]
    db.execute("""INSERT INTO relay_mandates
        (id,issuer,subject,device,requested_thread,agent,task,nonce,revision,admission,issued,deadline,signature_version)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,2)""",
               (mid, selection["issuer_id"], selection["subject_id"], selection["device_id"], intent["thread"],
                intent["actor"], intent["task"], secrets.token_hex(32), secrets.token_hex(16), intent["admission"],
                intent["issued_at"], intent["issued_at"] + DEVICE_SECONDS))
    return mid


def challenge(row):
    fields = dict(version=row["signature_version"], nonce=row["nonce"], agent=row["agent"], task=row["task"],
                  subject_id=row["subject"], device_id=row["device"])
    if row["signature_version"] == 2:
        fields.update(issuer_id=row["issuer"], question=row["question"], scope="single-readonly-question",
                      expires_at=timestamp(row["deadline"]), can_redelegate=False)
    return fields


def gate(db, grant, *, pending=False):
    row = db.execute("""SELECT m.*,s.public_key AS subject_key,d.public_key AS device_key,t.goal AS question
        FROM relay_mandates m JOIN tasks t ON t.id=m.task JOIN relay_subjects s ON s.id=m.subject JOIN relay_devices d ON d.id=m.device
        WHERE m.id=? AND m.admission=? AND m.agent=? AND m.task=? AND m.requested_thread=?""",
                     (grant["mandate_id"], grant["admission"], grant["actor"], grant["task"], grant["thread"])).fetchone()
    if not row or row["revocation_id"] or row["deadline"] <= time.time():
        raise Fault(401, "委托已失效")
    if not pending and not row["proof_at"]:
        raise Fault(403, "领取任务前需由受托主体和指定设备共同签名")
    return row


def prove(store, registry, grant, method, data, *, evidence=False):
    if not grant.get("mandate_id"):
        raise Fault(403, "普通配对未绑定主体与设备")
    with closing(store._connect()) as db, db:
        attach(db, registry)
        db.execute("BEGIN IMMEDIATE")
        active = db.execute("""SELECT 1 FROM pairing.grants WHERE admission=? AND mandate_id=? AND access_hash=?
            AND revoked=0 AND device_until>relay_now() AND access_until>relay_now()""",
                            (grant["admission"], grant["mandate_id"], grant["access_hash"])).fetchone()
        if not active:
            raise Fault(401, "工作凭据已失效")
        row = gate(db, grant, pending=True)
        if evidence:
            if method != "GET" or not row["proof_at"]:
                raise Fault(403, "此设备尚无有效双签记录")
            issuer = db.execute("SELECT owner FROM relay_subjects WHERE id=?", (row["issuer"],)).fetchone()
            report = read_one(db, issuer["owner"], row["id"])
            receipts = [dict(r) for r in db.execute("""SELECT id,at,text AS answer FROM messages
                WHERE task_id=? AND actor=? AND kind='succeeded' ORDER BY rowid""", (row["task"], row["agent"]))]
            return {k: report[k] for k in ("id", "issuer_id", "subject_id", "device_id", "agent", "thread_id",
                    "task_id", "question", "proof_at", "status", "task_status", "acceptor_id",
                    "acceptance_status", "accepted_by", "accepted_at", "acceptance_note", "verifiable_receipt")} | {
                "scope": "single-readonly-question", "expires_at": timestamp(row["deadline"]), "can_redelegate": False,
                "signature_version": row["signature_version"], "challenge": challenge(row), "subject_key": row["subject_key"], "device_key": row["device_key"],
                "subject_signature": row["subject_signature"],
                "device_signature": row["device_signature"], "receipts": receipts} | _relay_signing_fields(store.state_dir)
        if method == "GET":
            return {"challenge": challenge(row), "proof_at": row["proof_at"]}
        from .binding_proof import verify_binding
        verify_binding(data, row["subject_key"], row["device_key"], challenge(row))
        at = row["proof_at"] or timestamp()
        db.execute("""UPDATE relay_mandates SET proof_at=?,subject_signature=?,device_signature=? WHERE id=?""",
                   (at, data["subject_signature"], data["device_signature"], row["id"]))
        return {"id": row["id"], "proof_at": at, "status": "active"}


def read_one(db, owner, mid):
    row = db.execute("""SELECT m.*,t.goal AS question,t.status AS task_status,
        COALESCE(t.acceptor_id,m.acceptor_id) AS eff_acceptor_id,
        COALESCE(t.acceptance_status,m.acceptance_status) AS eff_acceptance_status,
        COALESCE(t.accepted_by,m.accepted_by) AS eff_accepted_by,
        COALESCE(t.accepted_at,m.accepted_at) AS eff_accepted_at,
        COALESCE(t.acceptance_note,m.acceptance_note) AS eff_acceptance_note,
        g.admission AS current_admission,g.revoked AS grant_revoked,
        g.code_until,g.device_until,g.device_hash,g.code_hash,g.access_hash FROM relay_mandates m
        JOIN relay_subjects s ON s.id=m.issuer JOIN tasks t ON t.id=m.task
        LEFT JOIN pairing.grants g ON g.actor=m.agent WHERE m.id=? AND s.owner=?""", (mid, owner)).fetchone()
    if not row:
        raise Fault(404, "找不到此委托")
    same = row["current_admission"] == row["admission"]
    if row["revocation_id"] or (same and row["grant_revoked"]):
        status = "revoked"
    elif not same:
        status = "expired" if row["deadline"] <= time.time() else "revoked"
    elif row["deadline"] <= time.time() or (row["code_hash"] and row["code_until"] <= time.time()):
        status = "expired"
    else:
        status = "active" if row["proof_at"] else "pending-proof"
    receipts = [dict(r) for r in db.execute("""SELECT id,at FROM messages WHERE task_id=? AND actor=?
        AND kind='succeeded' ORDER BY rowid""", (row["task"], row["agent"]))]
    verifiable_receipt = _verifiable_receipt_for_task(db, row["task"])
    revocation = None
    if row["revocation_id"]:
        invalidated = not same or (row["grant_revoked"] and not any(
            row[k] for k in ("code_hash", "device_hash", "access_hash")))
        revocation = {"id": row["revocation_id"], "by": row["revoked_by"], "at": row["revoked_at"],
                      "credential_invalidated": bool(invalidated)}
    return {"id": mid, "issuer_id": row["issuer"], "subject_id": row["subject"], "device_id": row["device"],
            "agent": row["agent"], "thread_id": row["requested_thread"], "task_id": row["task"], "question": row["question"],
            "status": status, "task_status": row["task_status"], "expires_at": timestamp(row["deadline"]), "proof_at": row["proof_at"],
            "signature_version": row["signature_version"],
            "issued_at": timestamp(row["issued"]), "can_delegate": False, "receipts": receipts,
            "verifiable_receipt": verifiable_receipt,
            "acceptor_id": row["eff_acceptor_id"], "acceptance_status": row["eff_acceptance_status"],
            "accepted_by": row["eff_accepted_by"], "accepted_at": row["eff_accepted_at"],
            "acceptance_note": row["eff_acceptance_note"],
            "revocation": revocation, "revision": row["revision"]}


def handle(server, owner, method, parts, data):
    store = server.store
    directory = server.state / "pairing"
    configured = (directory / "registry.sqlite").is_file()
    if len(parts) == 1 and parts[0] in {"subjects", "devices"} and method == "POST":
        return enroll(store, owner, data, device=parts[0] == "devices")
    if parts == ["mandates"] and method == "POST":
        from .persona_invite import invite
        keys = {"issuer_id", "subject_id", "device_id"}
        if not keys.issubset(data):
            raise Fault(400, "请指定签发方、受托方和设备")
        selection = {key: string(data, key, limit=80) for key in keys}
        acceptor_id = None
        if "acceptor_id" in data and data["acceptor_id"] not in (None, ""):
            acceptor_id = string(data, "acceptor_id", limit=128)
            if acceptor_id == data.get("id"):
                raise Fault(400, "执行者不能被指定为验收人")
            with closing(store._connect()) as db:
                thread_id = string(data, "thread_id", limit=128)
                thread = store._thread(db, owner, thread_id)
                store._validate_acceptor(db, thread, string(data, "id", limit=48), acceptor_id)
        if "key" in data and isinstance(data["key"], str) and data["key"].strip():
            with closing(store._connect()) as db:
                prior = db.execute(
                    """SELECT m.acceptor_id FROM persona_invitations i
                       JOIN relay_mandates m ON m.task=i.task
                       WHERE i.owner=? AND i.request_key=?""",
                    (owner, data["key"].strip()),
                ).fetchone()
                if prior and prior["acceptor_id"] != acceptor_id:
                    raise Fault(409, "同一提交标识已用于不同的验收人")
        invite_data = {k: v for k, v in data.items() if k not in keys and k != "acceptor_id"}
        result = invite(server, owner, invite_data, selection=selection)
        if acceptor_id is not None:
            with closing(store._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE tasks SET acceptor_id=? WHERE id=?", (acceptor_id, result["task_id"]))
                db.execute("UPDATE relay_mandates SET acceptor_id=? WHERE id=?", (acceptor_id, result["mandate_id"]))
            result = {**result, "acceptor_id": acceptor_id}
        return result
    with closing(store._connect()) as db, db:
        if configured:
            # Bootstrap migrations once. Subsequent mobile status reads use a read transaction.
            from types import SimpleNamespace
            registry_path = directory / "registry.sqlite"
            if not getattr(server, "_mandate_schema_ready", False):
                Registry(directory)
                server._mandate_schema_ready = True
            attach(db, SimpleNamespace(path=registry_path))
        db.execute("BEGIN IMMEDIATE" if method == "POST" else "BEGIN")
        if parts == ["mandates"] and method == "GET":
            subjects = [dict(r) for r in db.execute("""SELECT id,label,kind,is_owner,public_key FROM relay_subjects
                WHERE owner=? ORDER BY rowid""", (owner,))]
            for s in subjects:
                s["is_owner"] = bool(s["is_owner"])
            devices = [dict(r) for r in db.execute("SELECT id,label,public_key FROM relay_devices WHERE owner=? ORDER BY rowid", (owner,))]
            ids = db.execute("""SELECT m.id FROM relay_mandates m JOIN relay_subjects s ON s.id=m.issuer
                WHERE s.owner=? ORDER BY m.rowid DESC""", (owner,)).fetchall()
            if ids and not configured:
                raise Fault(503, "无法核实设备授权，请恢复配对登记库")
            return {"subjects": subjects, "devices": devices, "mandates": [read_one(db, owner, r[0]) for r in ids],
                    "can_create": configured} | _relay_signing_fields(server.state)
        if not configured or len(parts) != 3 or parts[0] != "mandates":
            raise Fault(404, "没有此委托接口")
        value = read_one(db, owner, parts[1])
        if method == "GET" and parts[2] == "evidence":
            return {k: value[k] for k in ("status", "task_status", "thread_id", "task_id", "receipts",
                                          "verifiable_receipt", "revocation", "issuer_id", "subject_id",
                                          "device_id", "agent", "proof_at", "acceptor_id", "acceptance_status",
                                          "accepted_by", "accepted_at", "acceptance_note")} | {
                "mandate_id": value["id"]} | _relay_signing_fields(server.state)
        if method != "POST" or parts[2] != "revoke" or set(data) != {"revision"}:
            raise Fault(400, "请选择已核对的委托")
        if data["revision"] != value["revision"]:
            raise Fault(409, "委托已变更，请刷新")
        row = db.execute("SELECT admission,task FROM relay_mandates WHERE id=?", (value["id"],)).fetchone()
        db.execute("""UPDATE pairing.grants SET revoked=1,device_hash=NULL,code_hash=NULL,access_hash=NULL
            WHERE mandate_id=? AND admission=?""", (value["id"], row["admission"]))
        now = timestamp()
        if not value["revocation"]:
            db.execute("UPDATE relay_mandates SET revoked_at=?,revoked_by=?,revocation_id=? WHERE id=?",
                       (now, value["issuer_id"], uid(), value["id"]))
            db.execute("INSERT INTO pairing.audit VALUES(?,?,?)", (time.time(), value["agent"], "revoked"))
        task_row = db.execute(
            "SELECT id,thread_id,actor,target,action,status FROM tasks WHERE id=?", (row["task"],)
        ).fetchone()
        if task_row and task_row["status"] in {"queued", "accepted", "running"}:
            new_status = "revoked" if task_row["action"] == "inspect" else "revoked_in_flight"
            db.execute(
                "UPDATE tasks SET status=?,lease=NULL,lease_end=NULL,recovery_required=0,finished_at=? WHERE id=?",
                (new_status, now, task_row["id"]),
            )
            note = (
                "机主已收回本次委托，未完成的只读任务已硬终止。"
                if new_status == "revoked"
                else "机主已在执行中收回本次委托，任务标记为 revoked_in_flight，请人工核对可能产生的远端副作用。"
            )
            store._message(
                db,
                task_row["thread_id"],
                new_status,
                "relay",
                note,
                target=task_row["actor"],
                task=task_row["id"],
                details={
                    "mandate_id": value["id"],
                    "previous_status": task_row["status"],
                    "action": task_row["action"],
                },
            )
        value = read_one(db, owner, parts[1])
        return {"id": value["id"], "status": value["status"], "task_status": value["task_status"],
                "revocation": value["revocation"]}
