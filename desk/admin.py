"""Initialize and maintain private identity directories on the relay host."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import time


from .fs_compat import atomic_replace, ensure_private_dir, ensure_private_file_permissions
from .owner import ensure_explicit_owner, installation_owner, owner_id
from .public_text import PRIVATE_MATERIAL

ACTOR_ID_RE = re.compile(r"^[a-z][a-z0-9._-]{1,47}$")
RESERVED_ACTORS = frozenset({"owner", "relay", "system", "all"})
PROTECTED_PRUNE_ACTORS = frozenset({"owner", "saber", "muse", "antigravity"})


CORE_MEMBERS = {
    "owner": ("机主", "用户", "user"),
}

DEMO_MEMBERS = {
    "backend": ("后端 Codex", "演示环境", "agent"),
    "expert": ("Expert / Hermes", "演示环境", "agent"),
    "frontend": ("前端 Codex", "演示环境", "agent"),
    "guest": ("云端成员", "云端", "agent"),
}

# Default member template only provisions the local owner; legacy demo fixtures are isolated in DEMO_MEMBERS.
MEMBERS = dict(CORE_MEMBERS)


def create_once(path, content):
    # Link a completely written private file; concurrent initializers keep the winner.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".init-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(name, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(name)


def init(state, *, seed_demo: bool = False, include_saber: bool = False):
    state = Path(state)
    ensure_private_dir(state, parents=True, exist_ok=True)
    path = state / "identities.json"
    if not path.is_file():
        keys = state / "tokens"
        ensure_private_dir(keys, parents=False, exist_ok=True)
        selected = dict(CORE_MEMBERS)
        if seed_demo:
            selected.update(DEMO_MEMBERS)
        identities = {}
        # Concurrent/repeated initialization must never silently rotate a live credential.
        for actor, (name, location, role) in selected.items():
            identity = dict(name=name, location=location, role=role, scopes=["demo"],
                            can_initiate=actor == "expert")
            if role == "user":
                identity["is_owner"] = True
            if actor != "guest":
                token_path = keys / actor
                if not token_path.is_file():
                    create_once(token_path, secrets.token_urlsafe(32) + "\n")
                token = token_path.read_text(encoding="utf-8").strip()
                if len(token) < 32:
                    raise ValueError(f"令牌文件不完整：{token_path}")
                identity["token_hash"] = hashlib.sha256(token.encode()).hexdigest()
            identities[actor] = identity
        create_once(path, json.dumps(identities, ensure_ascii=False, indent=2))
    if include_saber:
        ensure_saber_identity(state)
    return state


def list_identities(state, *, include_archived: bool = False):
    """Read identities.json from `state`, excluding archived members by default."""
    state = Path(state)
    id_path = state / "identities.json"
    if id_path.is_symlink():
        raise ValueError("拒绝通过符号链接读取 identities.json")
    if not id_path.is_file():
        return {}
    raw = json.loads(id_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("identities.json 格式无效")
    if include_archived:
        return {actor: dict(info) for actor, info in raw.items() if isinstance(info, dict)}
    return {
        actor: dict(info)
        for actor, info in raw.items()
        if isinstance(info, dict) and not info.get("archived")
    }


def ensure_saber_identity(
    state,
    *,
    form_id="knight",
    location=None,
    display_name=None,
    role_title=None,
    persona_prompt=None,
    visual_preset=None,
):
    """Idempotently register the local Saber coordinator identity & bearer token without rotating live tokens."""
    from .member_registry import FORM_ID_RE, VISUAL_PRESETS, MemberRegistry

    state = init(state)
    form = str(form_id or "knight").strip().lower()
    if not FORM_ID_RE.fullmatch(form):
        raise ValueError(f"无效的 Saber 形态：{form_id!r}")
    eff_preset = str(visual_preset or "").strip().lower()
    if eff_preset and eff_preset not in VISUAL_PRESETS:
        raise ValueError(f"无效的视觉预设：{visual_preset!r}")
    for val in (display_name, role_title, persona_prompt):
        if val and PRIVATE_MATERIAL.search(str(val)):
            raise ValueError("成员角色描述不得包含私有路径或凭据")
    from .auto_discovery import host_location_label

    loc = location or host_location_label()
    id_path = state / "identities.json"
    if id_path.is_symlink():
        raise ValueError("拒绝通过符号链接写入 identities.json")
    identities = json.loads(id_path.read_text(encoding="utf-8"))
    keys = ensure_private_dir(state / "tokens", parents=True, exist_ok=True)
    tok_path = keys / "saber"
    if not tok_path.is_file():
        create_once(tok_path, secrets.token_urlsafe(32) + "\n")
        ensure_private_file_permissions(tok_path, 0o600)
    token = tok_path.read_text(encoding="utf-8").strip()
    if len(token) < 24:
        raise ValueError(f"令牌文件不完整：{tok_path}")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

    has_custom_meta = any((display_name, role_title, persona_prompt, eff_preset))
    existing = identities.get("saber")
    if isinstance(existing, dict) and existing.get("token_hash"):
        if has_custom_meta:
            MemberRegistry(state / "central.sqlite", state_dir=state).sync_saber_persona(
                form,
                display_name=str(display_name or "").strip(),
                role_title=str(role_title or "").strip(),
                persona_prompt=str(persona_prompt or "").strip(),
                visual_preset=eff_preset,
            )
        return {"actor": "saber", "created": False, "form_id": form}

    scopes = ["demo"]
    for info in identities.values():
        if isinstance(info, dict) and info.get("is_owner") and info.get("scopes"):
            scopes = [str(s) for s in info["scopes"]]
            break

    saber_name = str(display_name or "").strip() or f"Saber ({form})"
    identities["saber"] = {
        "name": saber_name,
        "location": loc,
        "role": "agent",
        "scopes": scopes,
        "coordinator": True,
        "can_initiate": True,
        "token_hash": token_hash,
    }
    payload = (json.dumps(identities, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=state, prefix=".identities-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        ensure_private_file_permissions(tmp_name, 0o600)
        atomic_replace(tmp_name, id_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    if has_custom_meta or (state / "central.sqlite").is_file():
        MemberRegistry(state / "central.sqlite", state_dir=state).sync_saber_persona(
            form,
            display_name=saber_name,
            role_title=str(role_title or "").strip(),
            persona_prompt=str(persona_prompt or "").strip(),
            visual_preset=eff_preset,
        )
    return {"actor": "saber", "created": True, "form_id": form}


def _validate_actor_id(actor, *, allow_reserved=False):
    clean = str(actor or "").strip()
    if not ACTOR_ID_RE.fullmatch(clean):
        raise ValueError("成员标识须以小写字母开头，仅含小写字母、数字、点、下划线或连字符（2-48 位）")
    if not allow_reserved and clean in RESERVED_ACTORS:
        raise ValueError(f"成员标识 {clean!r} 为系统保留名称")
    return clean


def _validate_public_label(value, field, *, required=True, limit=80, default=""):
    raw = default if value is None else value
    if not isinstance(raw, str):
        raise ValueError(f"字段 {field} 须为字符串")
    clean = raw.strip()
    if required and not clean:
        raise ValueError(f"字段 {field} 不能为空")
    if len(clean) > limit:
        raise ValueError(f"字段 {field} 长度不能超过 {limit} 字符")
    if clean and PRIVATE_MATERIAL.search(clean):
        raise ValueError(f"字段 {field} 不得包含私有路径或凭据")
    return clean


def _atomic_write_identities(state, identities):
    state = Path(state)
    id_path = state / "identities.json"
    if id_path.is_symlink():
        raise ValueError("拒绝通过符号链接写入 identities.json")
    payload = (json.dumps(identities, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=state, prefix=".identities-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        ensure_private_file_permissions(tmp_name, 0o600)
        atomic_replace(tmp_name, id_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_actor_token(state, actor):
    keys = ensure_private_dir(Path(state) / "tokens", parents=True, exist_ok=True)
    tok_path = keys / actor
    if tok_path.is_symlink():
        raise ValueError("拒绝通过符号链接写入令牌文件")
    token = secrets.token_urlsafe(32)
    fd, tmp_name = tempfile.mkstemp(dir=keys, prefix=f".tok-{actor}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(token + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        ensure_private_file_permissions(tmp_name, 0o600)
        atomic_replace(tmp_name, tok_path)
        ensure_private_file_permissions(tok_path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return token, hashlib.sha256(token.encode("utf-8")).hexdigest(), tok_path


def add_collaborator(state, actor, *, name, location="协作者", scopes=()):
    """Create a room-scoped human collaborator (default scopes=[]) without disturbing the owner."""
    state = Path(state)
    clean_actor = _validate_actor_id(actor)
    clean_name = _validate_public_label(name, "name", required=True, limit=80)
    clean_loc = _validate_public_label(location, "location", required=True, limit=48, default="协作者")
    if isinstance(scopes, (str, bytes)):
        raise ValueError("scopes 须为字符串列表")
    clean_scopes = []
    for raw_scope in scopes or ():
        s = _validate_public_label(raw_scope, "scopes", required=True, limit=64)
        if s not in clean_scopes:
            clean_scopes.append(s)

    owner = ensure_explicit_owner(state)
    if clean_actor == owner:
        raise ValueError("不能覆写本机机主身份")
    id_path = state / "identities.json"
    if id_path.is_symlink():
        raise ValueError("拒绝通过符号链接读写 identities.json")
    identities = json.loads(id_path.read_text(encoding="utf-8"))
    existing = identities.get(clean_actor)
    if isinstance(existing, dict) and not existing.get("archived"):
        raise ValueError(f"成员标识已存在：{clean_actor}")

    token, token_hash, tok_path = _write_actor_token(state, clean_actor)
    identities[clean_actor] = {
        "name": clean_name,
        "location": clean_loc,
        "role": "user",
        "is_owner": False,
        "member_kind": "collaborator",
        "scopes": clean_scopes,
        "can_initiate": False,
        "token_hash": token_hash,
    }
    try:
        _atomic_write_identities(state, identities)
    except BaseException:
        try:
            tok_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {
        "actor": clean_actor,
        "name": clean_name,
        "location": clean_loc,
        "role": "user",
        "is_owner": False,
        "member_kind": "collaborator",
        "scopes": clean_scopes,
        "token": token,
        "token_path": str(tok_path),
    }


def add_byoa_agent(state, actor, *, name, principal_actor, location="伙伴本机 Agent"):
    """Create a room-scoped BYOA partner agent bound to a human principal_actor (scopes=[])."""
    state = Path(state)
    clean_actor = _validate_actor_id(actor)
    clean_name = _validate_public_label(name, "name", required=True, limit=80)
    clean_loc = _validate_public_label(location, "location", required=True, limit=48, default="伙伴本机 Agent")
    clean_principal = str(principal_actor or "").strip()
    if not clean_principal:
        raise ValueError("必须指定 BYOA Agent 所属的人类成员 principal_actor")

    owner = ensure_explicit_owner(state)
    if clean_actor == owner:
        raise ValueError("不能覆写本机机主身份")
    id_path = state / "identities.json"
    if id_path.is_symlink():
        raise ValueError("拒绝通过符号链接读写 identities.json")
    identities = json.loads(id_path.read_text(encoding="utf-8"))
    principal_info = identities.get(clean_principal)
    if not isinstance(principal_info, dict) or principal_info.get("role") != "user" or principal_info.get("archived"):
        raise ValueError(f"找不到有效的人类所属成员：{clean_principal}")
    existing = identities.get(clean_actor)
    if isinstance(existing, dict) and not existing.get("archived"):
        raise ValueError(f"成员标识已存在：{clean_actor}")

    token, token_hash, tok_path = _write_actor_token(state, clean_actor)
    identities[clean_actor] = {
        "name": clean_name,
        "location": clean_loc,
        "role": "agent",
        "member_kind": "byoa_agent",
        "principal_actor": clean_principal,
        "scopes": [],
        "can_initiate": False,
        "token_hash": token_hash,
    }
    try:
        _atomic_write_identities(state, identities)
    except BaseException:
        try:
            tok_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {
        "actor": clean_actor,
        "name": clean_name,
        "location": clean_loc,
        "role": "agent",
        "member_kind": "byoa_agent",
        "principal_actor": clean_principal,
        "scopes": [],
        "token": token,
        "token_path": str(tok_path),
    }


def revoke_actor_identity(state, actor, *, cascade_byoa=True):
    """Archive an actor identity, clear its token_hash, delete its token file, and cascade BYOA agents."""
    state = Path(state)
    clean_actor = str(actor or "").strip()
    if not clean_actor or "/" in clean_actor or "\\" in clean_actor or clean_actor in {".", ".."}:
        raise ValueError("无效的成员标识")
    id_path = state / "identities.json"
    if id_path.is_symlink():
        raise ValueError("拒绝通过符号链接读写 identities.json")
    identities = json.loads(id_path.read_text(encoding="utf-8"))
    if clean_actor not in identities or not isinstance(identities[clean_actor], dict):
        raise ValueError(f"找不到成员身份：{clean_actor}")
    owner = owner_id(identities)
    if clean_actor == owner or identities[clean_actor].get("is_owner") is True:
        raise ValueError("不能撤销本机机主身份")

    target_info = identities[clean_actor]
    is_user = target_info.get("role") == "user"
    target_info["archived"] = True
    target_info.pop("token_hash", None)

    cascaded_byoa = []
    if cascade_byoa and is_user:
        for aid, ainfo in identities.items():
            if aid == clean_actor or not isinstance(ainfo, dict):
                continue
            if ainfo.get("principal_actor") == clean_actor:
                ainfo["archived"] = True
                ainfo.pop("token_hash", None)
                cascaded_byoa.append(aid)

    _atomic_write_identities(state, identities)
    keys = state / "tokens"
    for revoked_id in [clean_actor, *cascaded_byoa]:
        tok_path = keys / revoked_id
        if tok_path.exists() and not tok_path.is_symlink():
            try:
                tok_path.unlink()
            except OSError:
                pass
    return {
        "actor": clean_actor,
        "revoked": True,
        "archived": True,
        "cascaded_byoa": cascaded_byoa,
    }


def _active_external_actors(state: Path) -> set[str]:
    """Detect actors backed by active pairings, cloud devices, remote spokes, or live task leases."""
    active: set[str] = set()
    pairing_dir = state / "pairing"
    if (pairing_dir / "registry.sqlite").is_file():
        try:
            from .pair_registry import roster as pair_roster

            for actor, row in pair_roster(pairing_dir, include_skills=False).items():
                if row.get("status") in {"paired", "pending"} or row.get("recent"):
                    active.add(actor)
        except Exception:
            pass
    cloud_dir = state / "cloud-devices"
    if cloud_dir.is_dir():
        try:
            for child in cloud_dir.iterdir():
                if child.is_dir() and (child / "device.json").is_file():
                    active.add(child.name)
        except OSError:
            pass
    db_path = state / "central.sqlite"
    if db_path.is_file():
        try:
            with closing(sqlite3.connect(str(db_path))) as conn:
                now = time.time()
                try:
                    for (target,) in conn.execute(
                        "SELECT DISTINCT target FROM tasks "
                        "WHERE status IN ('accepted', 'running') AND lease_end IS NOT NULL AND lease_end > ?",
                        (now,),
                    ):
                        if target:
                            active.add(str(target))
                except sqlite3.OperationalError:
                    pass
                try:
                    for (mid,) in conn.execute(
                        "SELECT id FROM avalon_members "
                        "WHERE (node_id IS NOT NULL AND node_id != '') OR execution_mode = 'remote_spoke'"
                    ):
                        if mid:
                            active.add(str(mid))
                except sqlite3.OperationalError:
                    pass
        except sqlite3.Error:
            pass
    return active


def prune_demo_members(state, *, apply: bool = False, names=None, active_actors=None):
    """Safely archive unattached legacy demo members in identities.json without touching SQLite history.

    Dry-run by default (`apply=False`). Never modifies `owner`, `saber`, `muse`, `antigravity`,
    human users, coordinators, auto-discovered/installed sources, or actors with active external links.
    """
    state = Path(state)
    id_path = state / "identities.json"
    if id_path.is_symlink():
        raise ValueError("拒绝通过符号链接读写 identities.json")
    if not id_path.is_file():
        return {
            "ok": True,
            "dry_run": not apply,
            "applied": False,
            "candidates": [],
            "archived": [],
            "skipped": [],
        }

    identities = json.loads(id_path.read_text(encoding="utf-8"))
    if not isinstance(identities, dict):
        raise ValueError("identities.json 格式无效")

    owner = owner_id(identities)
    external_active = _active_external_actors(state)
    if active_actors:
        external_active.update(str(a).strip() for a in active_actors if str(a).strip())

    if names:
        requested = list(dict.fromkeys(str(n).strip() for n in names if str(n).strip()))
    else:
        requested = [actor for actor in DEMO_MEMBERS if actor in identities]

    candidates = []
    skipped = []
    for actor in requested:
        info = identities.get(actor)
        if not isinstance(info, dict):
            skipped.append({"actor": actor, "reason": "not_found"})
            continue
        if info.get("archived"):
            skipped.append({"actor": actor, "reason": "already_archived"})
            continue
        if (
            actor in PROTECTED_PRUNE_ACTORS
            or actor == owner
            or info.get("is_owner") is True
            or info.get("role") == "user"
        ):
            skipped.append({"actor": actor, "reason": "protected"})
            continue
        source = str(info.get("source") or "").strip().lower()
        if (source and source != "demo") or info.get("adapter") or info.get("connection_mode"):
            skipped.append({"actor": actor, "reason": "installed_source"})
            continue
        if info.get("coordinator") is True:
            skipped.append({"actor": actor, "reason": "protected_coordinator"})
            continue
        if info.get("member_kind") in {"collaborator", "byoa_agent"} or info.get("principal_actor"):
            skipped.append({"actor": actor, "reason": "collaborator_or_byoa"})
            continue
        if (
            info.get("pairing_status")
            or info.get("bound_task")
            or info.get("external_task_only")
            or info.get("node_id")
            or actor in external_active
        ):
            skipped.append({"actor": actor, "reason": "active_external_connection"})
            continue
        candidates.append(actor)

    applied = False
    if apply and candidates:
        archived_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        for actor in candidates:
            identities[actor]["archived"] = True
            identities[actor]["archived_reason"] = "pruned_demo"
            identities[actor]["archived_at"] = archived_at
        _atomic_write_identities(state, identities)
        applied = True

    return {
        "ok": True,
        "dry_run": not apply,
        "applied": applied,
        "candidates": candidates,
        "archived": list(candidates) if apply else [],
        "skipped": skipped,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=["init", "login", "ensure-saber", "add-user", "add-byoa", "revoke-actor", "prune-demo"],
    )
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    parser.add_argument("--actor", default="")
    parser.add_argument("--name", default="")
    parser.add_argument("--location", default="")
    parser.add_argument("--principal", default="")
    parser.add_argument("--scope", action="append", default=[])
    parser.add_argument("--form", default="knight")
    parser.add_argument("--display-name", default="")
    parser.add_argument("--role-title", default="")
    parser.add_argument("--persona-prompt", default="")
    parser.add_argument("--visual-preset", default="")
    parser.add_argument("--seed-demo", action="store_true", help="初始化时一并创建历史 demo 示例成员（仅用于测试）")
    parser.add_argument("--with-saber", action="store_true", help="初始化时一并创建本机 Saber 成员")
    parser.add_argument("--apply", action="store_true", help="执行 prune-demo 时真实写入归档标记（默认仅 dry-run 预览）")
    parser.add_argument("--filter", action="append", default=[], help="prune-demo 按成员名称过滤（可重复或逗号分隔）")
    args = parser.parse_args()
    if args.operation == "init":
        init(args.state, seed_demo=args.seed_demo, include_saber=args.with_saber)
        mode_label = "demo 示例项目" if args.seed_demo else "本机项目"
        print(f"已初始化{mode_label}。在本机使用 python3 -m desk.admin login --state {args.state} 查看网页口令。")
    elif args.operation == "prune-demo":
        names = []
        for raw in args.filter or ():
            names.extend(part.strip() for part in str(raw).split(",") if part.strip())
        if args.actor:
            names.extend(part.strip() for part in str(args.actor).split(",") if part.strip())
        res = prune_demo_members(args.state, apply=args.apply, names=names or None)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.operation == "ensure-saber":
        res = ensure_saber_identity(
            args.state,
            form_id=args.form,
            display_name=args.display_name,
            role_title=args.role_title,
            persona_prompt=args.persona_prompt,
            visual_preset=args.visual_preset,
        )
        print(json.dumps(res, ensure_ascii=False))
    elif args.operation == "add-user":
        if not args.actor:
            parser.error("add-user 需要 --actor")
        res = add_collaborator(
            args.state,
            args.actor,
            name=args.name or args.display_name or args.actor,
            location=args.location or "协作者",
            scopes=args.scope,
        )
        print(json.dumps(res, ensure_ascii=False))
    elif args.operation == "add-byoa":
        if not args.actor or not args.principal:
            parser.error("add-byoa 需要 --actor 与 --principal")
        res = add_byoa_agent(
            args.state,
            args.actor,
            name=args.name or args.display_name or args.actor,
            principal_actor=args.principal,
            location=args.location or "伙伴本机 Agent",
        )
        print(json.dumps(res, ensure_ascii=False))
    elif args.operation == "revoke-actor":
        if not args.actor:
            parser.error("revoke-actor 需要 --actor")
        res = revoke_actor_identity(args.state, args.actor)
        print(json.dumps(res, ensure_ascii=False))
    else:
        target = args.actor.strip() if args.actor else installation_owner(args.state)
        if not target or "/" in target or "\\" in target or target in {".", ".."}:
            parser.error("无效的 --actor 参数")
        id_path = args.state / "identities.json"
        identities = json.loads(id_path.read_text(encoding="utf-8"))
        info = identities.get(target)
        if not isinstance(info, dict) or info.get("archived"):
            parser.exit(2, f"找不到有效的成员身份：{target}\n")
        print((args.state / "tokens" / target).read_text(encoding="utf-8").strip())


if __name__ == "__main__":
    main()
