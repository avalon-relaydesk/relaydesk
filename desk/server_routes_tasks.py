"""Task cancel/retry, route provenance badges, SSE publishers, and governance/member routes."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from .binding_proof import relay_public_key_info
from .fs_compat import atomic_replace, ensure_private_dir
from .member_registry import get_max_federated_nodes
from .node_federation import build_local_hub_identity
from .store import Fault, is_archived, timestamp

GOVERNANCE_POLICY_FILE = "governance-policy.json"
GOVERNANCE_MERGE_OPTIONS = ("human_only", "staged_dev_auto", "rollback_after_gate")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _default_governance_policy():
    return {
        "merge_policy": "human_only",
        "options": list(GOVERNANCE_MERGE_OPTIONS),
        "require_publication_check": True,
        "require_full_tests": True,
        "updated_at": None,
        "updated_by": None,
        "note": None,
    }


def read_governance_policy(state):
    state = Path(state)
    policy = _default_governance_policy()
    path = state / GOVERNANCE_POLICY_FILE
    if path.is_file() and not path.is_symlink():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            if raw.get("merge_policy") in GOVERNANCE_MERGE_OPTIONS:
                policy["merge_policy"] = raw["merge_policy"]
            if type(raw.get("require_publication_check")) is bool:
                policy["require_publication_check"] = raw["require_publication_check"]
            if type(raw.get("require_full_tests")) is bool:
                policy["require_full_tests"] = raw["require_full_tests"]
            if isinstance(raw.get("updated_at"), str):
                policy["updated_at"] = raw["updated_at"]
            if isinstance(raw.get("updated_by"), str):
                policy["updated_by"] = raw["updated_by"]
            if isinstance(raw.get("note"), str):
                policy["note"] = raw["note"]
    signing = relay_public_key_info(state, create=True)
    policy["relay_public_key"] = signing["public_key"]
    policy["relay_public_key_fingerprint"] = signing["fingerprint"]
    policy["relay_signing"] = signing
    return policy


def write_governance_policy(state, actor, data):
    allowed = {"merge_policy", "confirm", "require_publication_check", "require_full_tests", "note"}
    if not isinstance(data, dict) or data.keys() - allowed:
        raise Fault(400, "治理策略请求包含未允许字段")
    merge_policy = data.get("merge_policy")
    if not isinstance(merge_policy, str) or merge_policy not in GOVERNANCE_MERGE_OPTIONS:
        raise Fault(400, f"merge_policy 须为以下值之一：{', '.join(GOVERNANCE_MERGE_OPTIONS)}")
    if "confirm" in data and type(data["confirm"]) is not bool:
        raise Fault(400, "confirm 须为布尔值")
    if merge_policy != "human_only" and data.get("confirm") is not True:
        raise Fault(400, "切换离开 human_only 合并策略必须显式提供 confirm: true")
    current = read_governance_policy(state)
    require_pub = current["require_publication_check"]
    if "require_publication_check" in data:
        if type(data["require_publication_check"]) is not bool:
            raise Fault(400, "require_publication_check 须为布尔值")
        require_pub = data["require_publication_check"]
    require_tests = current["require_full_tests"]
    if "require_full_tests" in data:
        if type(data["require_full_tests"]) is not bool:
            raise Fault(400, "require_full_tests 须为布尔值")
        require_tests = data["require_full_tests"]
    note = None
    if "note" in data and data["note"] is not None:
        if not isinstance(data["note"], str) or len(data["note"]) > 500:
            raise Fault(400, "note 须为不超过 500 字的字符串")
        note = data["note"].strip() or None
    state = Path(state)
    ensure_private_dir(state, parents=True, exist_ok=True)
    path = state / GOVERNANCE_POLICY_FILE
    if path.is_symlink():
        raise Fault(400, "治理策略文件不能是符号链接")
    saved = {
        "merge_policy": merge_policy,
        "options": list(GOVERNANCE_MERGE_OPTIONS),
        "require_publication_check": require_pub,
        "require_full_tests": require_tests,
        "updated_at": timestamp(),
        "updated_by": actor,
        "note": note,
    }
    fd, tmp_name = tempfile.mkstemp(dir=state, prefix=".governance-policy-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(saved, ensure_ascii=False, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return read_governance_policy(state)


def validate_task_control_route(method: str, path: str) -> None:
    """Validate `/api/tasks/<uuid>/{cancel,retry}` path segments before hitting Store."""
    parts = [p for p in path.strip("/").split("/") if p]
    if (
        method == "POST"
        and len(parts) == 4
        and parts[:2] == ["api", "tasks"]
        and parts[3] in {"cancel", "retry"}
    ):
        if not _UUID_RE.fullmatch(parts[2]):
            raise Fault(400, "task_id 格式无效（须为合法 UUID）")


def lookup_task_meta(server, task_id):
    if not task_id:
        return None
    with closing(server.store._connect()) as conn:
        return conn.execute(
            "SELECT t.id, t.thread_id, t.actor, t.target, t.acceptor_id, t.action, t.status, p.scope "
            "FROM tasks t JOIN threads p ON p.id=t.thread_id WHERE t.id=?",
            (task_id,),
        ).fetchone()


def task_sse_actors(server, actor, row, extra=()):
    actors = {server.store.owner_id, actor}
    if row is not None:
        for field in ("actor", "target", "acceptor_id"):
            if row[field]:
                actors.add(row[field])
        actors.update(server._scope_coordinators(row["scope"]))
    for item in extra:
        if item:
            actors.add(item)
    actors.discard(None)
    actors.discard("")
    return actors


def handoff_sse_actors(server, path, actor, result):
    actors = {server.store.owner_id, actor}
    handoff_id = None
    if isinstance(result, dict):
        for field in ("from_actor", "to_actor", "coordinator_actor", "requester", "holder"):
            val = result.get(field)
            if isinstance(val, str) and val:
                actors.add(val)
        handoff_id = result.get("handoff_id") or (result.get("id") if "from_actor" in result else None)
    if not handoff_id:
        parts = [p for p in path.strip("/").split("/") if p]
        if len(parts) >= 3 and parts[:2] == ["api", "handoffs"]:
            handoff_id = parts[2]
    if handoff_id and (not isinstance(result, dict) or "from_actor" not in result):
        try:
            with closing(server.store._connect()) as conn:
                row = conn.execute(
                    "SELECT * FROM structured_handoffs WHERE id=?",
                    (handoff_id,),
                ).fetchone()
            if row is not None:
                keys = row.keys()
                for field in ("from_actor", "to_actor", "coordinator_actor"):
                    if field in keys and row[field]:
                        actors.add(row[field])
        except sqlite3.OperationalError:
            pass
    actors.discard(None)
    actors.discard("")
    return actors


def roundtable_sse_actors(server, path, actor, result):
    if isinstance(result, dict):
        turn_obj = result.get("turn") if isinstance(result.get("turn"), dict) else None
        is_pending = (
            result.get("approval_state") == "pending_principal"
            or (turn_obj is not None and turn_obj.get("approval_state") == "pending_principal")
        )
        if is_pending:
            principal = (
                (turn_obj.get("on_behalf_of") if turn_obj else None)
                or result.get("on_behalf_of")
                or result.get("principal_actor")
                or server.identities.get(actor, {}).get("principal_actor")
            )
            turn_actor = (turn_obj.get("actor") if turn_obj else None) or actor
            return {a for a in (principal, turn_actor) if isinstance(a, str) and a}
        if path.rstrip("/").endswith("/reject"):
            principal = (
                (turn_obj.get("on_behalf_of") if turn_obj else None)
                or result.get("on_behalf_of")
                or result.get("principal_actor")
                or actor
            )
            turn_actor = (turn_obj.get("actor") if turn_obj else None) or result.get("turn_actor")
            return {a for a in (principal, turn_actor, actor) if isinstance(a, str) and a}

    actors = set()
    rt_obj = None
    rt_id = None
    if isinstance(result, dict):
        if isinstance(result.get("roundtable"), dict):
            rt_obj = result["roundtable"]
        elif "participants" in result and "moderator" in result:
            rt_obj = result
        rt_id = result.get("roundtable_id") or (rt_obj.get("id") if rt_obj else result.get("id"))
    if not rt_id:
        parts = [p for p in path.strip("/").split("/") if p]
        if len(parts) >= 3 and parts[:2] == ["api", "roundtables"] and parts[2] != "redeem-invite":
            rt_id = parts[2]

    visibility = None
    moderator = None
    removed_actors = set()
    if rt_obj is not None:
        visibility = rt_obj.get("visibility", "owner_only")
        moderator = rt_obj.get("moderator")
        for p in rt_obj.get("participants") or ():
            if not isinstance(p, dict) or not p.get("actor"):
                continue
            if p.get("status", "active") == "active":
                actors.add(p["actor"])
            else:
                removed_actors.add(p["actor"])
    elif rt_id:
        try:
            with closing(server.store._connect()) as conn:
                rt_cols = {r[1] for r in conn.execute("PRAGMA table_info(roundtables)")}
                if "visibility" in rt_cols:
                    row = conn.execute(
                        "SELECT moderator, visibility FROM roundtables WHERE id=?",
                        (rt_id,),
                    ).fetchone()
                    if row is not None:
                        moderator = row["moderator"]
                        visibility = row["visibility"] or "owner_only"
                else:
                    row = conn.execute(
                        "SELECT moderator FROM roundtables WHERE id=?",
                        (rt_id,),
                    ).fetchone()
                    if row is not None:
                        moderator = row["moderator"]
                        visibility = "owner_only"
                part_cols = {r[1] for r in conn.execute("PRAGMA table_info(roundtable_participants)")}
                if "status" in part_cols:
                    for p in conn.execute(
                        "SELECT actor, status FROM roundtable_participants WHERE roundtable_id=?",
                        (rt_id,),
                    ).fetchall():
                        if not p["actor"]:
                            continue
                        if p["status"] == "active":
                            actors.add(p["actor"])
                        else:
                            removed_actors.add(p["actor"])
                else:
                    for p in conn.execute(
                        "SELECT actor FROM roundtable_participants WHERE roundtable_id=?",
                        (rt_id,),
                    ).fetchall():
                        if p["actor"]:
                            actors.add(p["actor"])
        except sqlite3.OperationalError:
            pass

    if (
        visibility == "owner_only"
        and moderator
        and moderator != server.store.owner_id
        and server.store._is_coordinator(moderator)
        and server.store.owner_id
        and server.store.owner_id not in removed_actors
    ):
        actors.add(server.store.owner_id)

    actors.discard(None)
    actors.discard("")
    return actors


def enrich_route_provenance(handler, actor, path, result):
    """Attach `route_provenance` metadata on messages and tasks (including `is_local` for UI hideLocal)."""
    if not isinstance(result, dict):
        return result
    ident = handler.server.identities.get(actor) or {}
    if handler.server.worker_only or handler.server.store.is_collaborator(actor) or ident.get("external_task_only"):
        return result

    parts = [p for p in path.strip("/").split("/") if p]
    is_thread = len(parts) == 3 and parts[:2] == ["api", "threads"]
    is_dispatch = parts == ["api", "dispatch"]
    is_task_ctrl = len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] in {"cancel", "retry"}
    if not (is_thread or is_dispatch or is_task_ctrl):
        return result

    try:
        local_node = build_local_hub_identity(handler.server)
        local_meta = {
            "node_id": local_node.node_id,
            "node_label": local_node.display_name or "本机",
            "transport": "local",
            "trust_tier": "owner_self",
            "is_remote": False,
            "is_local": True,
        }
    except Exception:
        local_meta = {
            "node_id": "local",
            "node_label": "本机",
            "transport": "local",
            "trust_tier": "owner_self",
            "is_remote": False,
            "is_local": True,
        }

    nodes_by_id = {}
    fed_store = getattr(handler.server, "node_federation", None)
    if fed_store is not None:
        try:
            for node in fed_store.list_nodes():
                nodes_by_id[node.node_id] = node
        except Exception:
            pass

    actor_node_map = {}
    reg = getattr(handler.server, "member_registry", None)
    if reg is not None:
        try:
            for mid, info in reg.by_id(identities_map=handler.server.identities).items():
                if info.get("node_id"):
                    actor_node_map[mid] = str(info["node_id"])
        except Exception:
            pass

    def _resolve_for(actor_name, details=None, ingress=None):
        if isinstance(details, dict):
            explicit = details.get("route_provenance")
            if isinstance(explicit, dict) and explicit.get("node_id"):
                out = dict(explicit)
                out.setdefault("is_remote", out["node_id"] != local_meta["node_id"])
                out.setdefault("is_local", not bool(out["is_remote"]))
                return out
            src_node = details.get("origin_node_id") or details.get("source_node") or details.get("node_id")
            if isinstance(src_node, str) and src_node.strip():
                src_clean = src_node.strip()
                if src_clean in nodes_by_id:
                    n = nodes_by_id[src_clean]
                    is_remote = n.node_id != local_meta["node_id"]
                    return {
                        "node_id": n.node_id,
                        "node_label": n.display_name or n.node_id,
                        "transport": (n.active_transport or "e2ee_relay") if is_remote else "local",
                        "trust_tier": getattr(n, "trust_tier", "external_peer") or "external_peer",
                        "is_remote": is_remote,
                        "is_local": not is_remote,
                    }
                if src_clean != local_meta["node_id"] and details.get("from_sync"):
                    return {
                        "node_id": src_clean,
                        "node_label": src_clean,
                        "transport": "e2ee_relay",
                        "trust_tier": "owner_self",
                        "is_remote": True,
                        "is_local": False,
                    }
        node_id = actor_node_map.get(actor_name or "")
        if node_id and node_id in nodes_by_id:
            n = nodes_by_id[node_id]
            is_remote = n.node_id != local_meta["node_id"]
            return {
                "node_id": n.node_id,
                "node_label": n.display_name or n.node_id,
                "transport": (n.active_transport or "lan_direct") if is_remote else "local",
                "trust_tier": getattr(n, "trust_tier", "owner_self") or "owner_self",
                "is_remote": is_remote,
                "is_local": not is_remote,
            }
        if ingress == "lan-peer":
            return {
                "node_id": f"peer:{actor_name or 'lan'}",
                "node_label": handler.server.identities.get(actor_name or "", {}).get("name") or (actor_name or "局域网节点"),
                "transport": "lan_direct",
                "trust_tier": "external_peer",
                "is_remote": True,
                "is_local": False,
            }
        return dict(local_meta)

    if isinstance(result.get("messages"), list):
        for msg in result["messages"]:
            if isinstance(msg, dict) and "route_provenance" not in msg:
                msg["route_provenance"] = _resolve_for(
                    msg.get("actor"),
                    details=msg.get("details"),
                    ingress=msg.get("ingress"),
                )
    for list_key in ("tasks", "pending_acceptance"):
        if isinstance(result.get(list_key), list):
            for task_item in result[list_key]:
                if isinstance(task_item, dict) and "route_provenance" not in task_item:
                    task_item["route_provenance"] = _resolve_for(task_item.get("target") or task_item.get("actor"))
    if isinstance(result.get("task"), dict) and "route_provenance" not in result["task"]:
        t = result["task"]
        t["route_provenance"] = _resolve_for(t.get("target") or t.get("actor"))
    return result


def publish_store_event(handler, actor, path, data, result):
    if not isinstance(result, dict):
        return
    parts = [p for p in path.strip("/").split("/") if p]
    owner_id = handler.server.store.owner_id

    if parts == ["api", "threads"]:
        scope = data.get("scope")
        actors = {actor, owner_id} | handler.server._scope_coordinators(scope)
        actors.discard(None)
        handler.server.event_bus.publish(
            "thread.created",
            {"thread_id": result.get("id"), "scope": scope, "actor": actor},
            actors=actors,
        )
        return

    if len(parts) == 4 and parts[:2] == ["api", "threads"] and parts[3] == "messages":
        thread_id = parts[2]
        scope = None
        thread_actor = None
        with closing(handler.server.store._connect()) as conn:
            trow = conn.execute("SELECT scope, actor FROM threads WHERE id=?", (thread_id,)).fetchone()
            if trow is not None:
                scope = trow["scope"]
                thread_actor = trow["actor"]
        target = data.get("target") or None
        actors = {actor, owner_id, thread_actor, target} | handler.server._scope_coordinators(scope)
        actors.discard(None)
        actors.discard("")
        ident = handler.server.identities.get(actor) or {}
        msg_kind = result.get("kind") or data.get("kind") or "chat"
        handler.server.event_bus.publish(
            "message.created",
            {
                "thread_id": thread_id,
                "message_id": result.get("id"),
                "actor": actor,
                "actor_name": ident.get("name") or actor,
                "target": target,
                "kind": msg_kind,
            },
            actors=actors,
        )
        return

    if (len(parts) == 4 and parts[:2] == ["api", "threads"] and parts[3] == "tasks") or parts == ["api", "dispatch"]:
        row = lookup_task_meta(handler.server, result.get("id"))
        if row is not None:
            handler.server.event_bus.publish(
                "task.created",
                {
                    "task_id": row["id"],
                    "thread_id": row["thread_id"],
                    "actor": row["actor"],
                    "target": row["target"],
                    "acceptor_id": row["acceptor_id"],
                    "action": row["action"],
                    "status": row["status"],
                },
                actors=task_sse_actors(handler.server, actor, row),
            )
        return

    if (len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "claim") or parts == ["api", "claim"]:
        claimed = result.get("task")
        if isinstance(claimed, dict) and claimed.get("id"):
            row = lookup_task_meta(handler.server, claimed["id"])
            handler.server.event_bus.publish(
                "task.claimed",
                {
                    "task_id": claimed["id"],
                    "thread_id": row["thread_id"] if row is not None else claimed.get("thread_id"),
                    "actor": actor,
                },
                actors=task_sse_actors(handler.server, actor, row),
            )
        return

    if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "events":
        task_id = parts[2]
        row = lookup_task_meta(handler.server, task_id)
        handler.server.event_bus.publish(
            "task.updated",
            {
                "task_id": task_id,
                "thread_id": row["thread_id"] if row is not None else None,
                "actor": actor,
                "status": result.get("status") or (row["status"] if row is not None else None),
            },
            actors=task_sse_actors(handler.server, actor, row),
        )
        return

    if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "decision":
        task_id = parts[2]
        row = lookup_task_meta(handler.server, task_id)
        handler.server.event_bus.publish(
            "task.decided",
            {
                "task_id": task_id,
                "thread_id": row["thread_id"] if row is not None else None,
                "actor": actor,
                "approved": bool(data.get("approve")),
                "status": result.get("status") or (row["status"] if row is not None else None),
            },
            actors=task_sse_actors(handler.server, actor, row),
        )
        return

    if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "accept":
        task_id = parts[2]
        row = lookup_task_meta(handler.server, task_id)
        handler.server.event_bus.publish(
            "task.accepted" if result.get("acceptance_status") == "verified" else "task.disputed",
            {
                "task_id": result.get("task_id"),
                "acceptance_status": result.get("acceptance_status"),
                "accepted_by": result.get("accepted_by"),
                "accepted_at": result.get("accepted_at"),
            },
            actors=task_sse_actors(handler.server, actor, row, extra=(result.get("acceptor_id"),)),
        )


def handle_collaborators_request(handler, actor, method, path, data):
    from . import admin

    handler.server.store.check_access(actor)
    if (
        handler.server.worker_only
        or actor != handler.server.store.owner_id
        or handler.server.identities.get(actor, {}).get("role") != "user"
    ):
        raise Fault(403, "协作者与 BYOA Agent 管理仅限本机机主")

    parts = [p for p in path.strip("/").split("/") if p]
    if parts == ["api", "collaborators"]:
        if method == "GET":
            collabs = []
            byoas = []
            with handler.server.lock:
                for key, val in handler.server.identities.items():
                    if is_archived(val):
                        continue
                    if val.get("member_kind") == "collaborator":
                        collabs.append({
                            "id": key,
                            "actor": key,
                            "name": val.get("name", key),
                            "location": val.get("location", "协作者"),
                            "role": val.get("role", "user"),
                            "member_kind": "collaborator",
                            "scopes": list(val.get("scopes") or ()),
                        })
                    elif val.get("member_kind") == "byoa_agent":
                        byoas.append({
                            "id": key,
                            "actor": key,
                            "name": val.get("name", key),
                            "location": val.get("location", "伙伴本机 Agent"),
                            "role": val.get("role", "agent"),
                            "member_kind": "byoa_agent",
                            "principal_actor": val.get("principal_actor"),
                            "scopes": list(val.get("scopes") or ()),
                        })
            return {"collaborators": collabs, "byoa_agents": byoas}
        if method == "POST":
            allowed = {"actor", "id", "name", "display_name", "location", "scopes", "key"}
            if data.keys() - allowed:
                raise Fault(400, "创建协作者请求包含未允许字段")
            target_actor = data.get("actor") or data.get("id") or ""
            target_name = data.get("name") or data.get("display_name") or target_actor
            location = data.get("location") if "location" in data and data["location"] is not None else "协作者"
            scopes = data.get("scopes") if "scopes" in data and data["scopes"] is not None else ()
            try:
                res = admin.add_collaborator(
                    handler.server.state,
                    target_actor,
                    name=target_name,
                    location=location,
                    scopes=scopes,
                )
            except ValueError as exc:
                msg = str(exc)
                if "已存在" in msg:
                    raise Fault(409, msg) from None
                raise Fault(400, msg) from None
            handler.server.reload_identities()
            handler.server.event_bus.publish(
                "members.updated",
                {"action": "collaborator_created", "actor": res["actor"]},
                owner_only=True,
            )
            return {
                "ok": True,
                "actor": res["actor"],
                "name": res["name"],
                "location": res["location"],
                "role": res["role"],
                "is_owner": False,
                "member_kind": res["member_kind"],
                "scopes": res["scopes"],
                "token": res["token"],
            }
        raise Fault(405, "协作者列表仅支持 GET 或 POST")

    if len(parts) == 4 and parts[:2] == ["api", "collaborators"] and parts[3] == "byoa":
        if method != "POST":
            raise Fault(405, "仅支持 POST 创建 BYOA Agent")
        principal = parts[2]
        allowed = {"actor", "id", "name", "display_name", "location", "key"}
        if data.keys() - allowed:
            raise Fault(400, "创建 BYOA Agent 请求包含未允许字段")
        byoa_actor = data.get("actor") or data.get("id") or ""
        byoa_name = data.get("name") or data.get("display_name") or byoa_actor
        location = data.get("location") if "location" in data and data["location"] is not None else "伙伴本机 Agent"
        try:
            res = admin.add_byoa_agent(
                handler.server.state,
                byoa_actor,
                name=byoa_name,
                principal_actor=principal,
                location=location,
            )
        except ValueError as exc:
            msg = str(exc)
            if "已存在" in msg:
                raise Fault(409, msg) from None
            if "找不到" in msg:
                raise Fault(404, msg) from None
            raise Fault(400, msg) from None
        handler.server.reload_identities()
        handler.server.event_bus.publish(
            "members.updated",
            {"action": "byoa_created", "actor": res["actor"], "principal_actor": principal},
            owner_only=True,
        )
        return {
            "ok": True,
            "actor": res["actor"],
            "name": res["name"],
            "location": res["location"],
            "role": res["role"],
            "member_kind": res["member_kind"],
            "principal_actor": res["principal_actor"],
            "scopes": res["scopes"],
            "token": res["token"],
        }

    if len(parts) == 4 and parts[:2] == ["api", "collaborators"] and parts[3] == "revoke":
        if method != "POST":
            raise Fault(405, "仅支持 POST 撤销协作者身份")
        target = parts[2]
        allowed = {"cascade_byoa", "key"}
        if data.keys() - allowed:
            raise Fault(400, "撤销协作者请求包含未允许字段")
        cascade_raw = data.get("cascade_byoa", True)
        if type(cascade_raw) is not bool:
            raise Fault(400, "cascade_byoa 须为布尔值")
        try:
            res = admin.revoke_actor_identity(handler.server.state, target, cascade_byoa=cascade_raw)
        except ValueError as exc:
            msg = str(exc)
            if "不能撤销" in msg:
                raise Fault(403, msg) from None
            if "找不到" in msg:
                raise Fault(404, msg) from None
            raise Fault(400, msg) from None

        revoked_actors = [target, *res["cascaded_byoa"]]
        now = timestamp()
        with closing(handler.server.store._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for rev_actor in revoked_actors:
                conn.execute(
                    "INSERT OR REPLACE INTO persona_revocations(actor, revision, at) VALUES (?, '*', ?)",
                    (rev_actor, now),
                )
            try:
                part_cols = {r[1] for r in conn.execute("PRAGMA table_info(roundtable_participants)")}
                if "status" in part_cols and revoked_actors:
                    slots = ",".join("?" for _ in revoked_actors)
                    if "revoked_by" in part_cols and "revoked_at" in part_cols:
                        conn.execute(
                            f"UPDATE roundtable_participants SET status='removed', revoked_at=?, revoked_by=? "
                            f"WHERE actor IN ({slots}) AND status='active'",
                            (now, actor, *revoked_actors),
                        )
                    elif "revoked_at" in part_cols:
                        conn.execute(
                            f"UPDATE roundtable_participants SET status='removed', revoked_at=? "
                            f"WHERE actor IN ({slots}) AND status='active'",
                            (now, *revoked_actors),
                        )
                    else:
                        conn.execute(
                            f"UPDATE roundtable_participants SET status='removed' "
                            f"WHERE actor IN ({slots}) AND status='active'",
                            tuple(revoked_actors),
                        )
            except sqlite3.OperationalError:
                pass

        handler.server.reload_identities()
        invalidated = 0
        for rev_actor in revoked_actors:
            invalidated += handler.server.invalidate_actor_sessions(rev_actor)
        handler.server.event_bus.publish(
            "members.updated",
            {"action": "actor_revoked", "actor": target, "cascaded_byoa": res["cascaded_byoa"]},
            owner_only=True,
        )
        return {
            "ok": True,
            "actor": target,
            "revoked": True,
            "cascaded_byoa": res["cascaded_byoa"],
            "sessions_invalidated": invalidated,
        }

    raise Fault(404, "找不到该协作者管理接口")


def handle_roundtable_request(handler, actor, method, path, data, query):
    from . import roundtable

    if handler.server.worker_only:
        raise Fault(403, "圆桌接口仅面向已认证协作成员与本机协作台")
    store = handler.server.store
    parts = [p for p in path.strip("/").split("/") if p]

    if parts == ["api", "roundtables", "redeem-invite"]:
        if method != "POST":
            raise Fault(405, "兑换圆桌邀请码仅支持 POST")
        result = roundtable.redeem_invite(store, actor, data, server=handler.server)
        handler.server.reload_identities()
        return result

    if len(parts) == 4 and parts[:2] == ["api", "roundtables"]:
        rt_id, action = parts[2], parts[3]
        if action == "invites":
            if method != "POST":
                raise Fault(405, "创建圆桌邀请码仅支持 POST")
            return roundtable.create_invite(store, actor, rt_id, data, server=handler.server)
        if action == "participants":
            if method != "POST":
                raise Fault(405, "邀请成员入席仅支持 POST")
            return roundtable.invite_participant(store, actor, rt_id, data, server=handler.server)
        if action == "leave":
            if method != "POST":
                raise Fault(405, "退出圆桌仅支持 POST")
            return roundtable.leave_roundtable(store, actor, rt_id, data, server=handler.server)
        if action == "cards":
            if method == "GET":
                return roundtable.list_context_cards(store, actor, rt_id)
            if method == "POST":
                return roundtable.add_context_card(store, actor, rt_id, data, server=handler.server)
            raise Fault(405, "上下文卡片仅支持 GET 或 POST")
        if action == "compact":
            if method != "POST":
                raise Fault(405, "触发上下文压缩仅支持 POST")
            return roundtable.compact_roundtable(store, actor, rt_id, data, server=handler.server)
        if action == "command-discuss":
            if method != "POST":
                raise Fault(405, "指挥 AI 展开讨论仅支持 POST")
            from . import roundtable_orchestrator

            return roundtable_orchestrator.command_discuss(store, actor, rt_id, data, server=handler.server)
        if action == "signoff":
            if method != "POST":
                raise Fault(405, "圆桌签收仅支持 POST")
            return roundtable.sign_roundtable(store, actor, rt_id, data, server=handler.server)
        if action == "finalize":
            if method != "POST":
                raise Fault(405, "圆桌定稿闭环仅支持 POST")
            return roundtable.finalize_roundtable(store, actor, rt_id, data, server=handler.server)

    if len(parts) == 5 and parts[:2] == ["api", "roundtables"]:
        rt_id, sub, item_id = parts[2], parts[3], parts[4]
        if sub == "participants":
            if method != "PATCH":
                raise Fault(405, "更新席位策略仅支持 PATCH")
            return roundtable.update_participant_policy(store, actor, rt_id, item_id, data, server=handler.server)
        if sub == "cards":
            if method != "GET":
                raise Fault(405, "读取上下文卡片全文仅支持 GET")
            return roundtable.get_context_card(store, actor, rt_id, item_id)

    if len(parts) == 6 and parts[:2] == ["api", "roundtables"]:
        rt_id, sub, item_id, op = parts[2], parts[3], parts[4], parts[5]
        if sub == "participants" and op == "remove":
            if method != "POST":
                raise Fault(405, "移除圆桌成员仅支持 POST")
            return roundtable.remove_participant(store, actor, rt_id, item_id, data, server=handler.server)
        if sub == "turns" and op == "approve":
            if method != "POST":
                raise Fault(405, "放行待确认发言仅支持 POST")
            return roundtable.approve_pending_turn(store, actor, rt_id, item_id, server=handler.server)
        if sub == "turns" and op == "reject":
            if method != "POST":
                raise Fault(405, "撤回待确认发言仅支持 POST")
            return roundtable.reject_pending_turn(store, actor, rt_id, item_id, server=handler.server)
        if sub == "turns" and op == "redact":
            if method != "POST":
                raise Fault(405, "脱敏折叠发言仅支持 POST")
            return roundtable.redact_turn(store, actor, rt_id, item_id, data, server=handler.server)
        if sub == "cards" and op == "withdraw":
            if method != "POST":
                raise Fault(405, "撤回上下文卡片仅支持 POST")
            return roundtable.withdraw_context_card(store, actor, rt_id, item_id, server=handler.server)
        if sub == "cards" and op == "pin":
            if method != "POST":
                raise Fault(405, "置顶上下文卡片仅支持 POST")
            return roundtable.pin_context_card(store, actor, rt_id, item_id, data, server=handler.server)

    return roundtable.handle(handler.server, actor, method, path, data, query)


def handle_members_request(handler, actor, method, path, data):
    handler.server.store.check_access(actor)
    if (
        handler.server.worker_only
        or actor != handler.server.store.owner_id
        or handler.server.identities.get(actor, {}).get("role") != "user"
    ):
        raise Fault(403, "自定义成员与角色管理仅限本机机主")
    if path == "/api/members/personas":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询成员与预设目录")
        return {
            "presets": handler.server.member_registry.list_presets(),
            "members": handler.server.member_registry.list_members(
                include_archived=True,
                identities_map=handler.server.identities,
            ),
            "max_federated_nodes": get_max_federated_nodes(),
        }
    if path == "/api/members":
        if method == "GET":
            return {
                "presets": handler.server.member_registry.list_presets(),
                "members": handler.server.member_registry.list_members(
                    include_archived=True,
                    identities_map=handler.server.identities,
                ),
                "max_federated_nodes": get_max_federated_nodes(),
            }
        if method == "POST":
            member = handler.server.member_registry.create_member(data)
            handler.server.reload_identities()
            handler.server.event_bus.publish(
                "members.updated",
                {"action": "created", "member_id": member["id"]},
                owner_only=True,
            )
            handler.server.event_bus.publish(
                "presence.seen",
                {"actor": member["id"], "action": "member_created"},
                owner_only=True,
            )
            return {"ok": True, "member": member, "token_issued": True}
        raise Fault(405, "仅支持 GET 或 POST 操作成员列表")
    parts = [p for p in path.strip("/").split("/") if p]
    if len(parts) == 3 and parts[:2] == ["api", "members"]:
        member_id = parts[2]
        if method == "GET":
            member = handler.server.member_registry.get_member(
                member_id,
                identities_map=handler.server.identities,
            )
            if member is None:
                raise Fault(404, "找不到该成员")
            return {"ok": True, "member": member}
        if method == "PATCH":
            member = handler.server.member_registry.update_member(member_id, data)
            handler.server.reload_identities()
            handler.server.event_bus.publish(
                "members.updated",
                {"action": "updated", "member_id": member["id"]},
                owner_only=True,
            )
            return {"ok": True, "member": member}
        raise Fault(405, "仅支持 GET 或 PATCH 修改成员")
    if len(parts) == 4 and parts[:2] == ["api", "members"] and parts[3] == "archive":
        if method != "POST":
            raise Fault(405, "仅支持 POST 归档或恢复成员")
        if set(data) != {"archived"} or type(data.get("archived")) is not bool:
            raise Fault(400, "请提交布尔值 archived")
        member = handler.server.member_registry.set_archived(parts[2], data["archived"])
        handler.server.reload_identities()
        if data["archived"]:
            handler.server.invalidate_actor_sessions(member["id"])
        handler.server.event_bus.publish(
            "members.updated",
            {"action": "archived" if data["archived"] else "restored", "member_id": member["id"]},
            owner_only=True,
        )
        handler.server.event_bus.publish(
            "presence.seen",
            {"actor": member["id"], "action": "member_archived" if data["archived"] else "member_restored"},
            owner_only=True,
        )
        return {"ok": True, "member": member}
    raise Fault(404, "找不到该成员管理接口")


def handle_governance_policy_request(handler, actor, method, data):
    handler.server.store.check_access(actor)
    if (
        handler.server.worker_only
        or actor != handler.server.store.owner_id
        or handler.server.identities.get(actor, {}).get("role") != "user"
    ):
        raise Fault(403, "治理策略仅限本机机主查看与修改")
    if method == "GET":
        return read_governance_policy(handler.server.state)
    if method == "POST":
        updated = write_governance_policy(handler.server.state, actor, data)
        handler.server.event_bus.publish(
            "governance.updated",
            {"merge_policy": updated["merge_policy"], "updated_at": updated["updated_at"]},
            owner_only=True,
        )
        return updated
    raise Fault(405, "治理策略仅支持 GET 或 POST")


__all__ = [
    "GOVERNANCE_MERGE_OPTIONS",
    "GOVERNANCE_POLICY_FILE",
    "_UUID_RE",
    "enrich_route_provenance",
    "handle_collaborators_request",
    "handle_governance_policy_request",
    "handle_members_request",
    "handle_roundtable_request",
    "handoff_sse_actors",
    "lookup_task_meta",
    "publish_store_event",
    "read_governance_policy",
    "roundtable_sse_actors",
    "task_sse_actors",
    "validate_task_control_route",
    "write_governance_policy",
]
