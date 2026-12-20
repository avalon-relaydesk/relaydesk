"""Federation trust-tier policy, ACL ceiling, identity model, and cross-node hop metadata.

Extracted from `desk/node_federation.py` during the Avalon v3.5.0-rc2 modular refactor.
Zero top-level OS-specific imports; re-exported 100% from `desk.node_federation` for compatibility.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass, field
import json
import math
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from . import e2ee
from .member_registry import (
    DEFAULT_MAX_FEDERATED_NODES,
    FORM_ID_RE,
    HARD_MAX_FEDERATED_NODES as MAX_FEDERATED_NODES_CAP,
    VISUAL_PRESETS,
    get_max_federated_nodes,
)
from .owner import owner_id as read_owner_id
from .public_text import PRIVATE_MATERIAL
from .sqlite_compat import configure_connection
from .store import Fault

MAX_FEDERATED_NODES = DEFAULT_MAX_FEDERATED_NODES
NODE_ONLINE_SECONDS = 75.0
NODE_IDLE_SECONDS = 300.0
MAX_WAIT_SECONDS = 45.0
MAX_FEDERATION_HOPS = 3
NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,47}$")

TRANSPORT_LAN_DIRECT = "lan_direct"
TRANSPORT_TAILSCALE_DIRECT = "tailscale_direct"
TRANSPORT_E2EE_RELAY = "e2ee_relay"
VALID_TRANSPORTS = frozenset({"", "local", TRANSPORT_LAN_DIRECT, TRANSPORT_TAILSCALE_DIRECT, TRANSPORT_E2EE_RELAY})

TRUST_TIER_OWNER_SELF = "owner_self"
TRUST_TIER_EXTERNAL_PEER = "external_peer"
VALID_TRUST_TIERS = frozenset({TRUST_TIER_OWNER_SELF, TRUST_TIER_EXTERNAL_PEER})
DEFAULT_TRUST_TIER = TRUST_TIER_EXTERNAL_PEER

OWNER_SELF_DEFAULT_KINDS: tuple[str, ...] = (
    "ping",
    "heartbeat",
    "saber_command",
    "a2a_jsonrpc",
    "roundtable",
    "handoff",
    "sync_owner_full",
    "sync_shared_room",
)
EXTERNAL_PEER_DEFAULT_KINDS: tuple[str, ...] = (
    "ping",
    "heartbeat",
)
EXTERNAL_PEER_MAX_KINDS: frozenset[str] = frozenset({
    "ping",
    "heartbeat",
    "roundtable",
    "handoff",
    "sync_shared_room",
})
VALID_FEDERATION_KINDS = frozenset(OWNER_SELF_DEFAULT_KINDS)

LAN_PROBE_TIMEOUT = 1.5
TAILSCALE_PROBE_TIMEOUT = 2.0
PAIR_PENDING_FILE = "pair-pending.json"
DEFAULT_PEER_PORT = 8768
PAIR_KEY_PREFIX = "avalon-pair://v1/"
MAX_PAIR_KEY_CHARS = 4096

SABER_FORMS: dict[str, dict[str, str]] = {
    "knight": {
        "id": "knight",
        "name": "圣光骑士",
        "en": "Celestial Knight",
        "role_summary": "中枢统筹与宪章守卫",
        "persona_focus": "擅长全局统筹、跨设备调度、圆桌仲裁与宪章红线守护。",
    },
    "scholar": {
        "id": "scholar",
        "name": "智慧学者",
        "en": "Arcane Scholar",
        "role_summary": "深度研究与方案推理",
        "persona_focus": "擅长代码架构剖析、长文资料梳理、严谨论证与知识沉淀。",
    },
    "traveler": {
        "id": "traveler",
        "name": "星海旅人",
        "en": "Starlight Traveler",
        "role_summary": "跨端游走与前线协同",
        "persona_focus": "擅长驻守 Windows / 移动终端，协调本机 CLI 成员并同步跨端进展。",
    },
    "explorer": {
        "id": "explorer",
        "name": "未来探索者",
        "en": "Horizon Explorer",
        "role_summary": "实验原型与工具探测",
        "persona_focus": "擅长前沿技术探索、多工具联动验证与自动化试验。",
    },
    "poet": {
        "id": "poet",
        "name": "梦境诗人",
        "en": "Dreamweaver Poet",
        "role_summary": "叙事表达与体验设计",
        "persona_focus": "擅长产品叙事、界面审美评审、文档润色与创意发散。",
    },
}

VALID_FORMS = frozenset(SABER_FORMS.keys())
VALID_VISUAL_PRESETS = VALID_FORMS


def _parse_int_strict(raw: Any, *, field: str = "value") -> int:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"invalid {field}")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError(f"invalid {field}")
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid {field}") from exc


def _parse_float_strict(raw: Any, *, field: str = "value") -> float:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"invalid {field}")
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid {field}") from exc
    if not math.isfinite(val):
        raise ValueError(f"invalid {field}")
    return val


@dataclass
class NodeIdentity:
    node_id: str
    form_id: str
    display_name: str
    role: str = "spoke"
    hostname: str = ""
    os_family: str = ""
    saber_a2a_url: str = ""
    local_agents: list[dict[str, Any]] = field(default_factory=list)
    last_seen: float = 0.0
    status: str = "online"
    paired_actor: str = ""
    updated_at: str = ""
    peer_ed25519_pub: str = ""
    peer_x25519_pub: str = ""
    sas_fingerprint: str = ""
    candidate_endpoints: list[dict[str, Any]] = field(default_factory=list)
    rendezvous_url: str = ""
    active_transport: str = ""
    last_probe_at: str = ""
    role_title: str = ""
    visual_preset: str = ""
    persona_meta: dict[str, Any] = field(default_factory=dict)
    trust_tier: str = DEFAULT_TRUST_TIER
    allowed_kinds: list[str] | None = None
    revoked_at: str = ""
    agent_card: dict[str, Any] = field(default_factory=dict)
    agent_card_verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        form_meta = resolve_form_metadata(
            self.form_id,
            display_name=self.display_name,
            role_title=self.role_title,
            visual_preset=self.visual_preset,
            persona_meta=self.persona_meta,
        )
        eff_tier = (
            self.trust_tier
            if self.trust_tier in VALID_TRUST_TIERS
            else (TRUST_TIER_OWNER_SELF if self.role == "hub" else DEFAULT_TRUST_TIER)
        )
        eff_kinds = effective_allowed_kinds(eff_tier, self.allowed_kinds)
        data = asdict(self)
        data["form_name"] = form_meta["name"]
        data["form_en"] = form_meta["en"]
        data["form_role"] = form_meta["role_summary"]
        data["role_title"] = form_meta["role_title"]
        data["visual_preset"] = form_meta["visual_preset"]
        data["persona_meta"] = dict(self.persona_meta) if isinstance(self.persona_meta, dict) else {}
        data["is_custom_form"] = form_meta["is_custom_form"]
        data["local_agent_count"] = len(self.local_agents)
        data["trust_tier"] = eff_tier
        data["allowed_kinds"] = eff_kinds
        data["revoked_at"] = str(self.revoked_at or "")
        data["revoked"] = bool(self.revoked_at)
        data["agent_card"] = dict(self.agent_card) if isinstance(self.agent_card, dict) else {}
        data["agent_card_verified"] = bool(self.agent_card_verified)
        data["has_e2ee"] = bool(
            (self.peer_ed25519_pub and (self.peer_x25519_pub or self.sas_fingerprint))
            or (self.role == "hub" and e2ee.crypto_available())
        )
        return data


def normalize_trust_tier(raw: Any, *, default: str = DEFAULT_TRUST_TIER) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if not isinstance(raw, str):
        raise Fault(400, "trust_tier 须为 owner_self 或 external_peer")
    candidate = raw.strip().lower()
    if candidate not in VALID_TRUST_TIERS:
        raise Fault(400, f"无效的信任级别：{raw!r}（仅支持 owner_self 或 external_peer）")
    return candidate


def default_allowed_kinds_for_tier(trust_tier: str) -> list[str]:
    return (
        list(OWNER_SELF_DEFAULT_KINDS)
        if str(trust_tier or "").strip().lower() == TRUST_TIER_OWNER_SELF
        else list(EXTERNAL_PEER_DEFAULT_KINDS)
    )


def normalize_allowed_kinds(raw: Any, *, trust_tier: str = DEFAULT_TRUST_TIER) -> list[str]:
    eff_tier = str(trust_tier or DEFAULT_TRUST_TIER).strip().lower()
    if eff_tier not in VALID_TRUST_TIERS:
        eff_tier = DEFAULT_TRUST_TIER
    if raw is None:
        return default_allowed_kinds_for_tier(eff_tier)
    if not isinstance(raw, (list, tuple, set)):
        raise Fault(400, "allowed_kinds 须为字符串列表")
    out: list[str] = []
    seen: set[str] = set()
    for item in list(raw)[:32]:
        if not isinstance(item, str):
            raise Fault(400, "allowed_kinds 中每一项须为字符串")
        kind = item.strip().lower()
        if not kind:
            continue
        if kind not in VALID_FEDERATION_KINDS:
            raise Fault(400, f"不支持的联邦权限类型：{item!r}")
        if eff_tier != TRUST_TIER_OWNER_SELF and kind not in EXTERNAL_PEER_MAX_KINDS:
            raise Fault(
                403,
                f"外部协作节点（external_peer）禁止授予高危指令权限：{kind!r}（仅本机自有节点 owner_self 可授权）",
            )
        if kind not in seen:
            seen.add(kind)
            out.append(kind)
    # Explicit empty list [] means zero allowed kinds (fail-closed; never silently fall back to defaults).
    return out


def effective_allowed_kinds(trust_tier: str, stored_kinds: list[str] | None) -> list[str]:
    eff_tier = trust_tier if trust_tier in VALID_TRUST_TIERS else DEFAULT_TRUST_TIER
    tier_cap = VALID_FEDERATION_KINDS if eff_tier == TRUST_TIER_OWNER_SELF else EXTERNAL_PEER_MAX_KINDS
    if stored_kinds is None:
        return default_allowed_kinds_for_tier(eff_tier)
    if isinstance(stored_kinds, list):
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in stored_kinds:
            if isinstance(item, str):
                k = item.strip().lower()
                if k in tier_cap and k not in seen:
                    seen.add(k)
                    cleaned.append(k)
        # Preserve explicit empty list [] as zero allowed kinds.
        return cleaned
    return default_allowed_kinds_for_tier(eff_tier)


def is_kind_allowed_for_node(node: NodeIdentity | None, kind: str) -> bool:
    if node is None or bool(node.revoked_at):
        return False
    clean_kind = str(kind or "").strip().lower()
    if not clean_kind:
        return False
    eff_tier = node.trust_tier if node.trust_tier in VALID_TRUST_TIERS else DEFAULT_TRUST_TIER
    if eff_tier != TRUST_TIER_OWNER_SELF and clean_kind not in EXTERNAL_PEER_MAX_KINDS:
        return False
    allowed = effective_allowed_kinds(eff_tier, node.allowed_kinds)
    return clean_kind in allowed


_TIER_RANK: dict[str, int] = {
    "external_peer": 1,
    "shared_room": 2,
    "owner_self": 3,
}


def compute_effective_caller_tier(peer_trust_tier: str, requested_caller_tier: str | None = None) -> str:
    """Compute strict least-privilege intersection of authenticated peer trust tier and requested caller_tier."""
    p_tier = str(peer_trust_tier or DEFAULT_TRUST_TIER).strip().lower()
    if p_tier not in _TIER_RANK:
        p_tier = DEFAULT_TRUST_TIER
    if not requested_caller_tier or not str(requested_caller_tier).strip():
        return p_tier
    r_tier = str(requested_caller_tier).strip().lower()
    if r_tier not in _TIER_RANK:
        return DEFAULT_TRUST_TIER
    return p_tier if _TIER_RANK[p_tier] <= _TIER_RANK[r_tier] else r_tier


def normalize_federation_hop_metadata(
    data: dict[str, Any] | None,
    *,
    from_node_id: str = "",
    peer_trust_tier: str = TRUST_TIER_OWNER_SELF,
    increment_hop: bool = False,
) -> dict[str, Any]:
    """Extract, sanitize, and optionally advance `hop_count`, `visited_nodes`, `caller_tier`, `caller_node_id`.

    Closes NEW-P0-04 by preserving cross-node cycle/hop detection metadata across the E2EE federation plane.
    """
    src = data if isinstance(data, dict) else {}
    raw_hop = src.get("hop_count")
    if isinstance(raw_hop, bool) or raw_hop is None:
        hop_count = 0
    else:
        try:
            hop_count = max(0, min(int(raw_hop), 64))
        except (TypeError, ValueError):
            hop_count = 0

    raw_visited = src.get("visited_nodes")
    visited_list: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_visited, str):
        raw_items: list[Any] = [part.strip() for part in raw_visited.split(",")]
    elif isinstance(raw_visited, (list, tuple, set)):
        raw_items = list(raw_visited)
    else:
        raw_items = []
    for item in raw_items[:32]:
        nid = str(item or "").strip().lower()[:64]
        if nid and nid not in seen:
            seen.add(nid)
            visited_list.append(nid)

    clean_from = str(from_node_id or "").strip().lower()[:64]
    if clean_from and clean_from not in seen:
        seen.add(clean_from)
        visited_list.append(clean_from)

    if increment_hop:
        hop_count = min(64, max(hop_count + 1, len(visited_list)))

    req_tier = str(src.get("caller_tier") or "").strip().lower() or None
    eff_tier = compute_effective_caller_tier(peer_trust_tier, req_tier)
    caller_node = clean_from or str(src.get("caller_node_id") or src.get("from_node") or "").strip().lower()[:64]
    return {
        "hop_count": hop_count,
        "visited_nodes": visited_list,
        "caller_tier": eff_tier,
        "caller_node_id": caller_node,
    }


def read_local_saber_token(state_dir: str | Path | None) -> str:
    """Read local Saber internal auth token preferring `<state>/tokens/saber` over owner token (custom owner_id aware)."""
    if state_dir is None:
        return ""
    state = Path(state_dir)
    candidates: list[Path] = [state / "tokens" / "saber"]
    owner_names: list[str] = []
    try:
        custom_owner = str(read_owner_id(state) or "").strip()
        if custom_owner:
            owner_names.append(custom_owner)
    except Exception:
        pass
    ident_path = state / "identities.json"
    if ident_path.is_file() and not ident_path.is_symlink():
        try:
            raw_idents = json.loads(ident_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw_idents, dict):
                for aid, info in raw_idents.items():
                    if isinstance(info, dict) and info.get("role") == "user":
                        clean_aid = str(aid or "").strip()
                        if clean_aid and clean_aid not in owner_names:
                            owner_names.append(clean_aid)
        except (OSError, ValueError):
            pass
    if "owner" not in owner_names:
        owner_names.append("owner")

    for owner_name in owner_names:
        if owner_name and "/" not in owner_name and "\\" not in owner_name and ".." not in owner_name:
            cand = state / "tokens" / owner_name
            if cand not in candidates:
                candidates.append(cand)

    for tok_path in candidates:
        try:
            if not tok_path.is_file() or tok_path.is_symlink():
                continue
            if tok_path.stat().st_size > 4096:
                continue
            token = tok_path.read_text(encoding="utf-8").strip()
            if token:
                return token
        except OSError:
            continue
    return ""


def normalize_form_id(raw: str | None, *, default: str = "knight") -> str:
    candidate = str(raw or "").strip().lower()
    if not candidate:
        return default
    if FORM_ID_RE.fullmatch(candidate):
        return candidate
    raise Fault(400, f"无效的 Saber 形态：{raw!r}（须为 2-32 位小写字母开头，仅含小写字母、数字、下划线或连字符）")


def normalize_visual_preset(raw: str | None, *, fallback: str = "knight") -> str:
    candidate = str(raw or "").strip().lower()
    return candidate if candidate in VALID_FORMS else fallback


def _sanitize_persona_meta(raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("display_name", "role_title", "persona_prompt", "visual_preset", "accent_tone", "en", "form_id"):
        if key in raw and raw[key] is not None:
            val = str(raw[key]).strip()[:2000 if key == "persona_prompt" else 120]
            if val:
                if PRIVATE_MATERIAL.search(val):
                    raise Fault(400, f"persona_meta.{key} 不得包含密钥、本机路径或私有凭据")
                if key == "visual_preset":
                    val = normalize_visual_preset(val, fallback="knight")
                out[key] = val
    caps_raw = raw.get("capabilities")
    if isinstance(caps_raw, list):
        caps: list[str] = []
        for item in caps_raw[:16]:
            s = str(item or "").strip()[:64]
            if not s:
                continue
            if PRIVATE_MATERIAL.search(s):
                raise Fault(400, "persona_meta.capabilities 不得包含密钥、本机路径或私有凭据")
            caps.append(s)
        if caps:
            out["capabilities"] = caps
    encoded = json.dumps(out, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > 4096:
        out.pop("persona_prompt", None)
    return out


def _load_state_persona(form_id: str, state_dir: str | Path | None) -> dict[str, Any]:
    if not state_dir:
        return {}
    state = Path(state_dir)
    db_path = state / "central.sqlite"
    if db_path.is_file():
        try:
            with closing(sqlite3.connect(db_path, isolation_level=None, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                configure_connection(conn, db_path, timeout_ms=5000, set_journal=False)
                row = conn.execute(
                    "SELECT * FROM avalon_members WHERE id=? AND archived=0",
                    (form_id,),
                ).fetchone()
                if row is not None:
                    try:
                        caps = json.loads(row["capabilities_json"] or "[]")
                    except ValueError:
                        caps = []
                    return {
                        "id": row["id"],
                        "display_name": row["display_name"],
                        "role_title": row["role_title"],
                        "persona_prompt": row["persona_prompt"],
                        "visual_preset": row["visual_preset"],
                        "accent_tone": row["accent_tone"],
                        "capabilities": caps if isinstance(caps, list) else [],
                    }
        except sqlite3.Error:
            pass
    for candidate in (state / "personas.json", state / "avalon-personas.json", state.parent / "avalon-personas.json"):
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        entries = []
        if isinstance(data, dict):
            for bucket in ("members", "presets"):
                if isinstance(data.get(bucket), list):
                    entries.extend(data[bucket])
        elif isinstance(data, list):
            entries.extend(data)
        for item in entries:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("form_id") or item.get("id") or "").strip().lower()
            if item_id == form_id:
                return dict(item)
    return {}


def resolve_form_metadata(
    form_id: str,
    *,
    display_name: str = "",
    role_title: str = "",
    visual_preset: str = "",
    persona_meta: dict[str, Any] | None = None,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    clean_form = str(form_id or "knight").strip().lower()
    is_builtin = clean_form in SABER_FORMS
    state_entry = _load_state_persona(clean_form, state_dir) if state_dir else {}
    meta_dict = persona_meta if isinstance(persona_meta, dict) else {}

    eff_preset = normalize_visual_preset(
        visual_preset or meta_dict.get("visual_preset") or state_entry.get("visual_preset"),
        fallback=(clean_form if is_builtin else "knight"),
    )
    base = SABER_FORMS.get(clean_form) or SABER_FORMS[eff_preset]
    eff_name = (
        str(meta_dict.get("display_name") or state_entry.get("display_name") or display_name or "").strip()
        or (base["name"] if is_builtin else clean_form)
    )
    eff_role = (
        str(role_title or meta_dict.get("role_title") or state_entry.get("role_title") or "").strip()
        or base["role_summary"]
    )
    eff_focus = (
        str(meta_dict.get("persona_prompt") or state_entry.get("persona_prompt") or "").strip()
        or base["persona_focus"]
    )
    eff_en = str(meta_dict.get("en") or state_entry.get("en") or "").strip() or (
        base["en"] if is_builtin else f"Custom ({eff_preset.title()})"
    )
    return {
        "id": clean_form,
        "name": eff_name,
        "en": eff_en,
        "role_summary": eff_role,
        "role_title": eff_role,
        "persona_focus": eff_focus,
        "visual_preset": eff_preset,
        "is_custom_form": not is_builtin,
    }


def normalize_node_id(raw: str | None) -> str:
    candidate = str(raw or "").strip().lower()
    if not NODE_ID_RE.fullmatch(candidate):
        raise Fault(400, "node_id 须为 2-48 位小写字母、数字、连字符、点或下划线")
    return candidate


def _clean_short(value: Any, fallback: str, *, limit: int = 80) -> str:
    text = str(value or "").strip()
    if not text:
        return fallback
    return text[:limit]


def _sanitize_a2a_url(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise Fault(400, "saber_a2a_url 格式无效")
    return text.rstrip("/")


def _sanitize_local_agents(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:32]:
        if isinstance(item, str) and item.strip():
            out.append({"id": item.strip()[:48], "name": item.strip()[:80], "online": True})
        elif isinstance(item, dict):
            aid = str(item.get("id") or item.get("actor") or "").strip()[:48]
            if not aid:
                continue
            out.append({
                "id": aid,
                "name": str(item.get("name") or aid).strip()[:80],
                "adapter": str(item.get("adapter") or "").strip()[:32],
                "online": bool(item.get("online", item.get("recent", True))),
                "source": str(item.get("source") or "local").strip()[:32],
            })
    return out


def compute_node_status(last_seen: float, *, now: float | None = None, is_local: bool = False) -> str:
    if is_local:
        return "online"
    ref = time.time() if now is None else float(now)
    age = max(0.0, ref - float(last_seen or 0.0))
    if age <= NODE_ONLINE_SECONDS:
        return "online"
    if age <= NODE_IDLE_SECONDS:
        return "idle"
    return "offline"


def default_os_family() -> str:
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def default_local_node_id(form_id: str) -> str:
    raw_host = re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().lower()).strip("-")[:20] or default_os_family()
    return f"{raw_host}-{form_id}"[:48]


__all__ = [
    "DEFAULT_MAX_FEDERATED_NODES",
    "DEFAULT_PEER_PORT",
    "DEFAULT_TRUST_TIER",
    "EXTERNAL_PEER_DEFAULT_KINDS",
    "EXTERNAL_PEER_MAX_KINDS",
    "FORM_ID_RE",
    "LAN_PROBE_TIMEOUT",
    "MAX_FEDERATED_NODES",
    "MAX_FEDERATED_NODES_CAP",
    "MAX_FEDERATION_HOPS",
    "MAX_PAIR_KEY_CHARS",
    "MAX_WAIT_SECONDS",
    "NODE_ID_RE",
    "NODE_IDLE_SECONDS",
    "NODE_ONLINE_SECONDS",
    "NodeIdentity",
    "OWNER_SELF_DEFAULT_KINDS",
    "PAIR_KEY_PREFIX",
    "PAIR_PENDING_FILE",
    "SABER_FORMS",
    "TAILSCALE_PROBE_TIMEOUT",
    "TRANSPORT_E2EE_RELAY",
    "TRANSPORT_LAN_DIRECT",
    "TRANSPORT_TAILSCALE_DIRECT",
    "TRUST_TIER_EXTERNAL_PEER",
    "TRUST_TIER_OWNER_SELF",
    "VALID_FEDERATION_KINDS",
    "VALID_FORMS",
    "VALID_TRANSPORTS",
    "VALID_TRUST_TIERS",
    "VALID_VISUAL_PRESETS",
    "VISUAL_PRESETS",
    "_clean_short",
    "_load_state_persona",
    "_parse_float_strict",
    "_parse_int_strict",
    "_sanitize_a2a_url",
    "_sanitize_local_agents",
    "_sanitize_persona_meta",
    "compute_effective_caller_tier",
    "compute_node_status",
    "default_allowed_kinds_for_tier",
    "default_local_node_id",
    "default_os_family",
    "effective_allowed_kinds",
    "get_max_federated_nodes",
    "is_kind_allowed_for_node",
    "normalize_allowed_kinds",
    "normalize_federation_hop_metadata",
    "normalize_form_id",
    "normalize_node_id",
    "normalize_trust_tier",
    "normalize_visual_preset",
    "read_local_saber_token",
    "resolve_form_metadata",
]
