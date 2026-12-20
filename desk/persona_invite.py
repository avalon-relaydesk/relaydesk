"""Issue a new external member one explicitly chosen, read-only question on an existing post."""
from contextlib import closing
from copy import copy
import hmac
import re
import secrets
import time

from .admin import create_once
from .enrollment import AGENT, identities
from .pair_registry import ACTOR, CODE_ALPHABET, CODE_SECONDS, DEVICE_SECONDS, Registry, external_hash, identity
from .peer_dialog import attach
from .public_text import PRIVATE_MATERIAL
from .store import Fault, as_json, string, timestamp, uid


def invitation_code(state, admission):
    # Recovery can repeat an undelivered HTTP response without saving plaintext codes in a database.
    key_path = state / "pairing" / "persona-invite-signing.key"
    if not key_path.exists():
        create_once(key_path, secrets.token_hex(32))
    secret = bytes.fromhex(key_path.read_text(encoding="ascii"))
    if len(secret) != 32:
        raise ValueError("邀请签发密钥无效")
    mac = hmac.digest(secret, ("relaydesk-persona-v1/" + admission).encode("ascii"), "sha256")
    return "".join(CODE_ALPHABET[b % len(CODE_ALPHABET)] for b in mac[:16])


def owner_thread(store, db, owner, thread_id):
    thread = store._thread(db, owner, thread_id)
    if thread["actor"] != owner:
        raise Fault(403, "请选择由你创建的原帖")
    return thread


def predecessor(db, owner, actor, grant, selection):
    """Allow another one-task admission only for the same previously proven relationship."""
    if not grant or not selection or not grant["mandate_id"] or not grant["external_task_only"]:
        raise Fault(409, "该名称已有成员记录，需要独立的首次配对身份")
    row = db.execute("""SELECT m.*,t.status,s.owner AS account FROM relay_mandates m
        JOIN tasks t ON t.id=m.task JOIN relay_subjects s ON s.id=m.issuer
        WHERE m.id=? AND m.admission=? AND m.agent=? AND t.target=m.agent""",
                     (grant["mandate_id"], grant["admission"], actor)).fetchone()
    if (not row or row["account"] != owner or not row["proof_at"] or row["task"] != grant["task"]
            or (row["issuer"], row["subject"], row["device"]) != tuple(
                selection[k] for k in ("issuer_id", "subject_id", "device_id"))):
        raise Fault(409, "只有原来已签署的主体、设备和 Agent 可以复用此成员标识")
    if row["status"] not in {"succeeded", "failed"}:
        raise Fault(409, "此成员的上一任务尚未终结")
    if not grant["revoked"] and grant["device_until"] > time.time() and row["deadline"] > time.time():
        raise Fault(409, "请先收回尚有效的上一份委托")
    return grant["admission"]


def reserve(store, registry, owner, actor, thread_id, question, key, selection=None):
    # The intent survives a host crash even if only one of the two database files commits later.
    with closing(store._connect()) as db, db:
        attach(db, registry)
        db.execute("BEGIN IMMEDIATE")
        owner_thread(store, db, owner, thread_id)
        intent = db.execute("SELECT * FROM persona_invitations WHERE owner=? AND request_key=?",
                            (owner, key)).fetchone()
        selection_json = as_json(selection or {})
        if selection:
            from .mandate import choice
            choice(db, owner, selection)
        if intent:
            if intent["binding_selection"] != selection_json:
                raise Fault(409, "同一提交标识已用于不同的授权对象")
            if (intent["actor"], intent["thread"], intent["question"]) != (actor, thread_id, question):
                raise Fault(409, "此提交标识已用于另一份邀请")
            return dict(intent)
        exists = db.execute("""SELECT 1 FROM pairing.grants WHERE actor=?
            UNION ALL SELECT 1 FROM persona_invitations WHERE actor=?
            UNION ALL SELECT 1 FROM tasks WHERE actor=? OR target=?
            UNION ALL SELECT 1 FROM messages WHERE actor=? OR target=? LIMIT 1""", (actor,) * 6).fetchone()
        replaces = None
        if exists:
            grant = db.execute("SELECT * FROM pairing.grants WHERE actor=?", (actor,)).fetchone()
            replaces = predecessor(db, owner, actor, grant, selection)
            # Fence the interval between reserving an intent and publishing its task and grant.
            waiting = db.execute("""SELECT 1 FROM persona_invitations WHERE actor=? AND replaces=?
                AND issued_at>?""", (actor, replaces, time.time() - CODE_SECONDS)).fetchone()
            if waiting:
                raise Fault(409, "同一成员已有正在签发的下一项委托，请重试原提交")
        count = db.execute("SELECT COUNT(*) FROM tasks WHERE thread_id=?", (thread_id,)).fetchone()[0]
        if count >= store.max_tasks:
            raise Fault(409, "本帖已达到任务数上限")
        intent = dict(owner=owner, request_key=key, actor=actor, thread=thread_id, question=question,
                      task=uid(), admission=secrets.token_hex(16), issued_at=time.time(), binding_selection=selection_json, replaces=replaces)
        db.execute("""INSERT INTO persona_invitations(owner,request_key,actor,thread,question,task,admission,issued_at,binding_selection,replaces)
            VALUES(:owner,:request_key,:actor,:thread,:question,:task,:admission,:issued_at,:binding_selection,:replaces)""", intent)
        return intent


def publish(store, registry, intent, code, selection=None):
    owner, actor = intent["owner"], intent["actor"]
    thread_id, task = intent["thread"], intent["task"]
    issued = intent["issued_at"]
    with closing(store._connect()) as db, db:
        attach(db, registry)
        db.execute("BEGIN IMMEDIATE")
        thread = owner_thread(store, db, owner, thread_id)
        if time.time() >= issued + CODE_SECONDS:
            raise Fault(409, "本份一次性邀请已过期")
        if actor in store.identities:
            raise Fault(409, "该成员已具备本机身份")
        grant = db.execute("SELECT * FROM pairing.grants WHERE actor=?", (actor,)).fetchone()
        if grant and intent["replaces"] and grant["admission"] == intent["replaces"]:
            predecessor(db, owner, actor, grant, selection)
            db.execute("DELETE FROM pairing.grants WHERE actor=? AND admission=?", (actor, intent["replaces"]))
            grant = None
        domain = "mandate" if selection else "code"
        if grant and (grant["admission"] != intent["admission"] or grant["task"] != task
                      or grant["thread"] != thread_id or grant["scope"] != thread["scope"]
                      or grant["revoked"] or grant["code_hash"] != external_hash(domain, code)
                      or grant["device_hash"] != "pending:" + intent["admission"]
                      or grant["follow_after"] is not None or not grant["external_task_only"]
                      or min(grant["code_until"], grant["device_until"]) <= time.time()):
            raise Fault(409, "该邀请已兑领、已失效或已有其他授权，请刷新核对")
        existing = db.execute("""SELECT t.actor,t.target,t.thread_id,t.goal,t.action,s.stage FROM tasks t
            LEFT JOIN discussion_steps s ON s.task_id=t.id WHERE t.id=?""", (task,)).fetchone()
        if existing:
            if tuple(existing) != (owner, actor, thread_id, intent["question"], "inspect", "direct"):
                raise Fault(409, "绑定问题的记录已变更")
        else:
            store.identities = {**store.identities, actor: identity(thread["scope"])}
            store._start_task(db, owner, thread, {
                "mode": "question", "target": actor, "action": "inspect", "version": "persona-single-v1",
                "goal": intent["question"], "hint": "本次公开问答",
                "acceptance": "就机主的公开问题，在此任务提交只读答复。",
            }, task_id=task)
        mid = None
        if selection:
            from .mandate import bind
            mid = bind(db, intent, selection)
            if grant and grant["mandate_id"] != mid:
                raise Fault(409, "旧授权与委托记录不匹配")
        if not grant:
            registry.write_grant(db, actor, thread["scope"], thread_id, task, code, intent["admission"],
                                 issued, external=True, mandate_id=mid)
    return dict(id=actor, thread_id=thread_id, task_id=task, code="-".join(code[i:i+4] for i in range(0, 16, 4)),
                expires_at=timestamp(issued + CODE_SECONDS), device_expires_at=timestamp(issued + DEVICE_SECONDS)) | ({"mandate_id": mid} if mid else {})


def invite(server, owner, data, *, selection=None):
    if set(data) != {"id", "thread_id", "question", "key"}:
        raise Fault(400, "邀请仅接受成员、原帖、公开问题和提交标识")
    actor = string(data, "id", limit=48)
    if actor in {owner, "relay", AGENT} or not ACTOR.fullmatch(actor):
        raise Fault(400, "请选择独立的小写英文成员名")
    thread_id = string(data, "thread_id", limit=128)
    question = string(data, "question", limit=4000)
    if PRIVATE_MATERIAL.search(question) or re.search(r"\b(?:10\.|192\.168\.|127\.|172\.(?:1[6-9]|2\d|3[01])\.)\d+\.", question):
        raise Fault(400, "问题将交给外部成员，请移除私人路径、内网地址和凭据")
    key = string(data, "key", limit=160)
    state = server.state
    store = copy(server.store)
    store.identities = identities(state)
    if actor in store.identities:
        raise Fault(409, "已有本机成员不能通过此入口重新签发")
    directory = state / "pairing"
    if not (directory / "registry.sqlite").is_file():
        raise Fault(409, "此中继尚未配置设备配对服务")
    registry = Registry(directory)
    intent = reserve(store, registry, owner, actor, thread_id, question, key, selection)
    return publish(store, registry, intent, invitation_code(state, intent["admission"]), selection)
