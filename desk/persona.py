"""Owner-facing authority cards. Each card describes a grant the relay actually enforces."""
from contextlib import closing
import re
import sqlite3
import time

from .enrollment import AGENT, PROFILE, identities
from .pair_registry import Registry, UNTIL_REVOKED, roster
from .public_text import PRIVATE_MATERIAL
from .sqlite_compat import configure_connection
from .store import Fault, credential_revision, is_archived, timestamp


AUDIT_LABELS = {
    "issue": "机主签发单任务邀请", "issue-follow-owner": "机主签发持续只读邀请",
    "owner-confirmed-device": "机主确认设备指纹", "paired": "设备完成配对",
    "trust-until-revoked": "机主允许此设备持续接单直至撤销",
    "renewed": "设备续领工作票", "assigned": "切换到下一项授权任务", "revoked": "机主收回授权",
    "declared-skills": "成员更新公开的业务技能",
}
PAIR_CAPABILITIES = ["领取已指派的只读任务", "在原帖回复并提交任务回执"]
LOCAL_CAPABILITIES = ["查看授权项目的原帖", "接单并提交任务回执", "从正在办理的任务发起协作"]
POLICIES = {
    "single": "仅限机主绑定的一项任务，在对应原帖读写。",
    "external-single": "仅可领取机主选定的问题并提交该任务回执。原帖标题、其他问题和聊天记录均保持私有。",
    "follow-owner": "在同一项目接收机主后续的只读派单。另获对话邀请后，可在指定原帖向指定成员提问。",
    "local": "可读写获准项目的原帖。只读任务可直接接单，敏感动作须经机主逐项批准。",
    "lan": "仅可在机主指定的联调原帖处理绑定的只读任务。",
    "unconnected": "尚无可用于接单的凭据。",
}


def card_for(member):
    """Portable projection. Do not export local labels, project names, activity, or bearer material."""
    kind = member["kind"]
    if kind == "paired":
        connection = {
            "protocol": "RelayDesk paired HTTPS v1",
            "authentication": "机主签发一次性邀请。配对后使用有时限的 Bearer 工作票。",
            "endpoints": {"self": "GET /api/pair/card", "declare": "POST /api/pair/card", "claim": "POST /api/claim",
                          "event": "POST /api/tasks/{task}/events"},
            "example": "领取只读核验问题，给出依据，并将结果提交至同一任务。",
        }
    else:
        connection = {"protocol": "RelayDesk", "authentication": "外部成员须先向机主申请独立邀请。"}
    return {
        "schema": "relaydesk.member-card.v1", "id": member["id"], "name": member["id"],
        "identity": "身份仅在签发此名片的中继内有效。厂商或个人的归属需要独立核验。",
        "skills": member["capabilities"], "status": member["status"],
        "declaredSkills": member.get("declared_skills", []),
        "declarationSource": "业务技能由持有此授权的成员自述。能执行的操作仍以机主授权为准。",
        "authorization": {"principal": "中继机主", "scope": member["policy"],
                          "expiresAt": member["expires_at"], "revocable": member.get("revocable", True)},
        "connection": connection,
    }


def declared_skills(data):
    if set(data) != {"skills"} or not isinstance(data["skills"], list) or len(data["skills"]) > 8:
        raise Fault(400, "最多声明八项公开业务技能")
    names, skills = set(), []
    for item in data["skills"]:
        if not isinstance(item, dict) or set(item) != {"id", "name", "description"}:
            raise Fault(400, "每项业务技能需要 id、name 和 description")
        identifier = item["id"]
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", identifier) or identifier in names:
            raise Fault(400, "技能标识需要唯一的小写英文短名")
        names.add(identifier)
        fields = [item["name"], item["description"]]
        for value, limit in zip(fields, (60, 240)):
            if (not isinstance(value, str) or not value.strip() or len(value) > limit
                    or not re.fullmatch(r"[\w \-.,，。！？!?、()（）《》]+", value)
                    or PRIVATE_MATERIAL.search(value)
                    or re.search(r"(?:\d{1,3}\.){3}\d{1,3}|\blocalhost\b|[a-zA-Z0-9_-]{40,}", value, re.I)):
                raise Fault(400, "只可提交可对外共享的技能名称和简短说明")
        skills.append(dict(id=identifier, name=fields[0].strip(), description=fields[1].strip()))
    return skills


def paired_card(registry, grant, method, data):
    skills = registry.card_skills(grant, declared_skills(data) if method == "POST" else None)
    follow = grant["follow_after"] is not None
    return card_for({"id": grant["actor"], "kind": "paired", "capabilities": PAIR_CAPABILITIES,
                     "status": "paired", "policy": POLICIES["external-single" if grant["external_task_only"]
                                                           else "follow-owner" if follow else "single"],
                     "expires_at": paired_expiry(grant), "declared_skills": skills})


def paired_expiry(grant):
    return None if grant["device_until"] == UNTIL_REVOKED else timestamp(grant["device_until"])


def activity_by_actor(db, scopes):
    slots = ",".join("?" for _ in scopes) or "NULL"
    rows = db.execute(f"""SELECT m.actor, COUNT(*) AS sent,
        SUM(CASE WHEN m.kind='succeeded' AND m.actor=t.target THEN 1 ELSE 0 END) AS completed,
        MAX(m.at) AS last_at FROM messages m JOIN threads p ON p.id=m.thread_id
        LEFT JOIN tasks t ON t.id=m.task_id
        WHERE p.scope IN ({slots}) AND m.kind IN ('chat','followup','succeeded')
        GROUP BY m.actor""", tuple(scopes))
    return {row["actor"]: {k: row[k] for k in ("sent", "completed", "last_at")} for row in rows}


def pair_audits(directory, actors):
    if not actors:
        return {}
    result = {actor: [] for actor in actors}
    reg_path = directory / "registry.sqlite"
    if not reg_path.is_file():
        return result
    with closing(sqlite3.connect(reg_path, timeout=10)) as db:
        configure_connection(db, reg_path, timeout_ms=10000, set_journal=False)
        db.execute("PRAGMA query_only=ON")
        for actor in actors:
            rows = db.execute("""SELECT at,operation FROM audit
                WHERE actor=? AND rowid>=COALESCE((SELECT MAX(rowid) FROM audit
                    WHERE actor=? AND operation IN ('issue','issue-follow-owner')),0)
                ORDER BY rowid DESC LIMIT 8""", (actor, actor))
            result[actor] = [{"at": timestamp(at), "operation": AUDIT_LABELS.get(op, "设备授权变更")}
                             for at, op in rows]
    return result


def members(server, owner):
    state = server.state
    # Read the configured identities, since the service's in-memory map also contains cached pairs.
    ids = identities(state)
    owner_scopes = set(ids[owner]["scopes"])
    pairs = roster(state / "pairing")
    visible_pairs = {actor for actor in pairs if pairs[actor]["scope"] in owner_scopes}
    audit = pair_audits(state / "pairing", visible_pairs)
    with closing(server.store._connect()) as db:
        db.execute("BEGIN")
        activity = activity_by_actor(db, sorted(owner_scopes))
        withdrawn = {(r["actor"], r["revision"]): r["at"] for r in db.execute("SELECT * FROM persona_revocations")}
    reg = getattr(server, "member_registry", None)
    reg_map = reg.by_id(identities_map=ids) if reg is not None else {}
    result = []
    for actor in dict.fromkeys([*ids, *pairs]):
        info = ids.get(actor, {})
        if info.get("role", "agent") != "agent":
            continue
        if is_archived(info):
            continue
        pair = pairs.get(actor)
        scopes = [pair["scope"]] if pair else info["scopes"]
        visible = sorted(owner_scopes.intersection(scopes))
        if not visible:
            continue
        revision = credential_revision(actor, info)
        expires, events = None, []
        if pair:
            kind, status, policy = "paired", pair["status"], pair["policy"]
            if pair["external_only"]:
                policy = "external-single"
            revision, expires = pair["revision"], paired_expiry(pair)
            capabilities, events = PAIR_CAPABILITIES, audit[actor]
        elif actor == AGENT and "lan_deadline" in info:
            kind, policy, capabilities = "lan", "lan", PAIR_CAPABILITIES
            status = "expired" if info["lan_deadline"] <= time.time() else "active"
            expires = timestamp(info["lan_deadline"])
            marker = state / PROFILE / "revoked"
            if marker.exists():
                status = "revoked"
                events = [{"at": timestamp(marker.stat().st_mtime), "operation": AUDIT_LABELS["revoked"]}]
        elif info.get("token_hash"):
            kind, status, policy = "local", "active", "local"
            capabilities = LOCAL_CAPABILITIES + (["发起项目的首项任务"] if info.get("can_initiate") else [])
        else:
            kind, status, policy, capabilities = "unconnected", "unconnected", "unconnected", []
        if not pair and (actor, revision) in withdrawn:
            status = "revoked"
            events = [{"at": withdrawn[actor, revision], "operation": AUDIT_LABELS["revoked"]}]
        member = {
            "id": actor, "name": info.get("name", actor), "location": info.get("location", "配对设备"),
            "role": "agent", "scopes": visible, "kind": kind, "status": status,
            "principal": ids[owner].get("name", owner), "capabilities": capabilities,
            "policy": POLICIES[policy], "expires_at": expires, "revision": revision,
            "declared_skills": pair["declared_skills"] if pair else [],
            "mandate_id": pair.get("mandate_id") if pair else None,
            "revocable": bool(revision and set(scopes) <= owner_scopes and status not in {"expired", "revoked"}),
            "activity": activity.get(actor, {"sent": 0, "completed": 0, "last_at": None}), "audit": events,
        }
        member["card"] = card_for(member)
        reg_item = reg_map.get(actor)
        if reg_item:
            member["display_name"] = reg_item["display_name"]
            member["role_title"] = reg_item["role_title"]
            member["persona_prompt"] = reg_item["persona_prompt"]
            member["visual_preset"] = reg_item["visual_preset"]
            member["accent_tone"] = reg_item["accent_tone"]
            member["execution_mode"] = reg_item["execution_mode"]
            member["is_custom"] = reg_item["is_custom"]
            member["persona_capabilities"] = reg_item["capabilities"]
            member["node_id"] = reg_item.get("node_id")
        result.append(member)
    return result


def handle(server, owner, method, path, data):
    if (server.worker_only or owner != server.store.owner_id
            or server.identities.get(owner, {}).get("role") != "user"):
        raise Fault(403, "仅机主可查看和管理成员授权")
    if method == "GET" and path == "/api/personas":
        reg = getattr(server, "member_registry", None)
        payload = {"members": members(server, owner),
                   "can_manage_mandates": True, "can_invite": (server.state / "pairing" / "registry.sqlite").is_file()}
        if reg is not None:
            payload["presets"] = reg.list_presets()
        return payload
    segments = path.split("/")
    if len(segments) >= 4 and segments[:3] == ["", "api", "personas"] and segments[3] in {"subjects", "devices", "mandates"}:
        from .mandate import handle as mandate_handle
        return mandate_handle(server, owner, method, segments[3:], data)
    if method == "POST" and path == "/api/personas/invite":
        from .persona_invite import invite
        return invite(server, owner, data)
    parts = path.split("/")
    if len(parts) != 5 or parts[:3] != ["", "api", "personas"]:
        raise Fault(404, "没有此授权接口")
    actor, operation = parts[3:]
    member = next((m for m in members(server, owner) if m["id"] == actor), None)
    if not member:
        raise Fault(404, "找不到此范围内的成员")
    if method == "GET" and operation == "card":
        return member["card"]
    if method != "POST" or operation != "revoke":
        raise Fault(404, "没有此授权接口")
    if set(data) != {"revision"} or not isinstance(data["revision"], str) or not data["revision"]:
        raise Fault(400, "请提交所核对的授权版本")
    revision = data["revision"]
    if member["revision"] != revision:
        raise Fault(409, "授权已变更，请刷新后核对")
    if member["status"] != "revoked" and not member["revocable"]:
        raise Fault(409, "当前没有可收回的有效授权")
    if member.get("mandate_id"):
        from .mandate import handle as mandate_handle
        mid = member["mandate_id"]
        with closing(server.store._connect()) as db:
            row = db.execute("SELECT revision FROM relay_mandates WHERE id=? AND agent=?", (mid, actor)).fetchone()
        if not row:
            raise Fault(409, "委托记录变更，请刷新")
        result = mandate_handle(server, owner, "POST", ["mandates", mid, "revoke"], {"revision": row["revision"]})
        return {"id": actor, "status": result["status"], "revocation": result["revocation"]}
    if member["kind"] == "paired":
        Registry(server.state / "pairing").revoke(actor, expected=revision)
    else:
        with closing(server.store._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            identity = identities(server.state).get(actor, {})
            if credential_revision(actor, identity) != revision:
                raise Fault(409, "授权已变更，请刷新后核对")
            db.execute("INSERT OR IGNORE INTO persona_revocations VALUES(?,?,?)", (actor, revision, timestamp()))
        if member["kind"] == "lan":
            (server.state / PROFILE / "revoked").touch(mode=0o600, exist_ok=True)
    return {"id": actor, "status": "revoked"}
