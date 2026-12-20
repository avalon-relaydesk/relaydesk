"""Custom Avalon Member & Persona Registry backed by central.sqlite (`avalon_members`) and identities.json."""
from __future__ import annotations

import argparse
from contextlib import closing
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any

from .fs_compat import atomic_replace, ensure_private_dir, ensure_private_file_permissions
from .public_text import PRIVATE_MATERIAL
from .sqlite_compat import configure_connection
from .store import Fault, is_archived, timestamp


def _default_host_location() -> str:
    from .auto_discovery import host_location_label

    return host_location_label()

MEMBER_ID_RE = re.compile(r"^[a-z][a-z0-9._-]{1,47}$")
FORM_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
ADAPTER_RE = re.compile(r"^[a-z0-9_-]{0,32}$")
NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,47}$")

RESERVED_MEMBER_IDS = frozenset({"owner", "relay", "system", "all"})
VISUAL_PRESETS: tuple[str, ...] = ("knight", "scholar", "traveler", "explorer", "poet")
ACCENT_TONES = frozenset({"gold", "cobalt", "teal", "emerald", "amber", "slate"})
EXECUTION_MODES = frozenset({"local_cli", "saber_sidecar", "remote_spoke", "mcp_external"})

ORIGIN_TYPES = frozenset({"local", "federated", "cloud"})
CONNECTION_MODES = frozenset({
    "mcp_stdio",
    "mcp_http",
    "worker_poll",
    "saber_sidecar",
    "cloud_api",
    "pull_only",
})
CLOUD_HOST_NODE_ID = "cloud"
CLOUD_ACTOR_IDS = frozenset({"muse", "muse-code", "muse_code"})
_LOCAL_CLI_ADAPTERS = frozenset({"codex", "claude", "hermes", "gemini", "opencode"})
_LOCAL_CLI_ACTOR_IDS = frozenset({"codex", "claude", "hermes", "expert", "backend", "frontend"})
_CONNECTION_MODE_ALIASES: dict[str, str] = {
    "mcp_stdio": "mcp_stdio",
    "stdio": "mcp_stdio",
    "desktop_mcp": "mcp_stdio",
    "mcp_http": "mcp_http",
    "mcp_remote": "mcp_http",
    "mcp_sse": "mcp_http",
    "mcp_external": "mcp_http",
    "edge_mcp": "mcp_http",
    "worker_poll": "worker_poll",
    "cli_worker": "worker_poll",
    "local_cli": "worker_poll",
    "worker": "worker_poll",
    "saber_sidecar": "saber_sidecar",
    "sidecar": "saber_sidecar",
    "cloud_api": "cloud_api",
    "cloud": "cloud_api",
    "pull_only": "pull_only",
    "remote_spoke": "pull_only",
}


class DisambiguationFault(Fault):
    """HTTP 409 fault raised when a bare @actor matches multiple nodes and requires actor@node_id."""

    def __init__(
        self,
        message: str,
        *,
        actor_id: str = "",
        candidates: list[str] | None = None,
        candidate_members: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(409, message)
        self.actor_id = str(actor_id or "").strip().lower()
        self.candidates: list[str] = list(candidates or ())
        self.candidate_members: list[dict[str, Any]] = list(candidate_members or ())

    def to_response_body(self) -> dict[str, Any]:
        return {
            "error": self.message,
            "error_code": "target_ambiguous",
            "actor": self.actor_id,
            "candidates": list(self.candidates),
            "candidate_members": list(self.candidate_members),
        }

DEFAULT_MAX_FEDERATED_NODES = 32
HARD_MAX_FEDERATED_NODES = 128

_PRESET_DEFAULT_TONE: dict[str, str] = {
    "knight": "cobalt",
    "scholar": "teal",
    "traveler": "gold",
    "explorer": "emerald",
    "poet": "amber",
}

BUILTIN_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "knight",
        "form_id": "knight",
        "visual_preset": "knight",
        "name": "圣光骑士",
        "display_name": "圣光骑士",
        "en": "Celestial Knight",
        "role_title": "中枢统筹与宪章守卫",
        "role_summary": "中枢统筹与宪章守卫",
        "persona_prompt": "擅长全局统筹、跨设备调度、圆桌仲裁与宪章红线守护。",
        "persona_focus": "擅长全局统筹、跨设备调度、圆桌仲裁与宪章红线守护。",
        "capabilities": ["全局统筹", "跨设备调度", "圆桌仲裁", "宪章守护"],
        "accent_tone": "cobalt",
        "is_preset": True,
    },
    {
        "id": "scholar",
        "form_id": "scholar",
        "visual_preset": "scholar",
        "name": "智慧学者",
        "display_name": "智慧学者",
        "en": "Arcane Scholar",
        "role_title": "深度研究与方案推理",
        "role_summary": "深度研究与方案推理",
        "persona_prompt": "擅长代码架构剖析、长文资料梳理、严谨论证与知识沉淀。",
        "persona_focus": "擅长代码架构剖析、长文资料梳理、严谨论证与知识沉淀。",
        "capabilities": ["架构剖析", "资料梳理", "严谨推理", "知识沉淀"],
        "accent_tone": "teal",
        "is_preset": True,
    },
    {
        "id": "traveler",
        "form_id": "traveler",
        "visual_preset": "traveler",
        "name": "星海旅人",
        "display_name": "星海旅人",
        "en": "Starlight Traveler",
        "role_title": "跨端游走与前线协同",
        "role_summary": "跨端游走与前线协同",
        "persona_prompt": "擅长驻守 Windows / 移动终端，协调本机 CLI 成员并同步跨端进展。",
        "persona_focus": "擅长驻守 Windows / 移动终端，协调本机 CLI 成员并同步跨端进展。",
        "capabilities": ["跨端协同", "本地扫描", "状态回传", "前线执行"],
        "accent_tone": "gold",
        "is_preset": True,
    },
    {
        "id": "explorer",
        "form_id": "explorer",
        "visual_preset": "explorer",
        "name": "未来探索者",
        "display_name": "未来探索者",
        "en": "Horizon Explorer",
        "role_title": "实验原型与工具探测",
        "role_summary": "实验原型与工具探测",
        "persona_prompt": "擅长前沿技术探索、多工具联动验证与自动化试验。",
        "persona_focus": "擅长前沿技术探索、多工具联动验证与自动化试验。",
        "capabilities": ["原型验证", "工具探测", "沙箱实验", "自动化测试"],
        "accent_tone": "emerald",
        "is_preset": True,
    },
    {
        "id": "poet",
        "form_id": "poet",
        "visual_preset": "poet",
        "name": "梦境诗人",
        "display_name": "梦境诗人",
        "en": "Dreamweaver Poet",
        "role_title": "叙事表达与体验设计",
        "role_summary": "叙事表达与体验设计",
        "persona_prompt": "擅长产品叙事、界面审美评审、文档润色与创意发散。",
        "persona_focus": "擅长产品叙事、界面审美评审、文档润色与创意发散。",
        "capabilities": ["叙事表达", "审美评审", "文案润色", "创意发散"],
        "accent_tone": "amber",
        "is_preset": True,
    },
)

BUILTIN_PRESET_MAP: dict[str, dict[str, Any]] = {p["id"]: p for p in BUILTIN_PRESETS}

SCHEMA = """
CREATE TABLE IF NOT EXISTS avalon_members (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    role_title TEXT NOT NULL,
    persona_prompt TEXT NOT NULL,
    capabilities_json TEXT NOT NULL,
    visual_preset TEXT NOT NULL,
    accent_tone TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    adapter TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    coordinator INTEGER NOT NULL DEFAULT 0,
    is_preset INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    node_id TEXT,
    principal_actor TEXT,
    origin_type TEXT NOT NULL DEFAULT '',
    host_node_id TEXT NOT NULL DEFAULT '',
    connection_mode TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS avalon_members_archived ON avalon_members(archived, updated_at);
"""

_AVALON_MEMBER_COLUMNS: tuple[tuple[str, str], ...] = (
    ("display_name", "TEXT NOT NULL DEFAULT ''"),
    ("role_title", "TEXT NOT NULL DEFAULT ''"),
    ("persona_prompt", "TEXT NOT NULL DEFAULT ''"),
    ("capabilities_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("visual_preset", "TEXT NOT NULL DEFAULT 'knight'"),
    ("accent_tone", "TEXT NOT NULL DEFAULT 'cobalt'"),
    ("execution_mode", "TEXT NOT NULL DEFAULT 'local_cli'"),
    ("adapter", "TEXT NOT NULL DEFAULT ''"),
    ("scopes_json", "TEXT NOT NULL DEFAULT '[\"demo\"]'"),
    ("coordinator", "INTEGER NOT NULL DEFAULT 0"),
    ("is_preset", "INTEGER NOT NULL DEFAULT 0"),
    ("archived", "INTEGER NOT NULL DEFAULT 0"),
    ("node_id", "TEXT"),
    ("principal_actor", "TEXT"),
    ("origin_type", "TEXT NOT NULL DEFAULT ''"),
    ("host_node_id", "TEXT NOT NULL DEFAULT ''"),
    ("connection_mode", "TEXT NOT NULL DEFAULT ''"),
    ("created_at", "TEXT NOT NULL DEFAULT ''"),
    ("updated_at", "TEXT NOT NULL DEFAULT ''"),
)


def get_max_federated_nodes() -> int:
    raw = os.environ.get("AVALON_MAX_FEDERATED_NODES", "")
    text = str(raw).strip()
    if not text:
        return DEFAULT_MAX_FEDERATED_NODES
    try:
        value = int(text)
    except ValueError:
        return DEFAULT_MAX_FEDERATED_NODES
    return max(1, min(value, HARD_MAX_FEDERATED_NODES))


max_federated_nodes = get_max_federated_nodes


def validate_member_id(raw: Any) -> str:
    if not isinstance(raw, str):
        raise Fault(400, "成员 id 须为 2-48 位小写字母、数字、点、下划线或连字符")
    candidate = raw.strip()
    if not MEMBER_ID_RE.fullmatch(candidate):
        raise Fault(400, "成员 id 须以小写字母开头，长度为 2-48 位，仅可包含小写字母、数字、点、下划线或连字符")
    if candidate in RESERVED_MEMBER_IDS:
        raise Fault(400, f"成员 id {candidate!r} 为系统保留标识")
    return candidate


def validate_form_id(raw: Any, *, default: str | None = None) -> str:
    candidate = str(raw or "").strip().lower()
    if not candidate:
        if default is not None:
            return default
        raise Fault(400, "形态 form_id 不能为空")
    if not FORM_ID_RE.fullmatch(candidate):
        raise Fault(400, f"无效的形态标识：{raw!r}（须为 2-32 位小写字母开头，仅含小写字母、数字、下划线或连字符）")
    return candidate


def _clean_public_text(
    value: Any,
    field: str,
    *,
    required: bool = True,
    limit: int = 240,
    default: str = "",
) -> str:
    if value is None:
        if required:
            raise Fault(400, f"字段 {field} 不能为空")
        return default
    if not isinstance(value, str):
        raise Fault(400, f"字段 {field} 须为字符串")
    text = value.strip()
    if required and not text:
        raise Fault(400, f"字段 {field} 不能为空")
    if len(text) > limit:
        raise Fault(400, f"字段 {field} 长度超过上限（{limit}）")
    if text and PRIVATE_MATERIAL.search(text):
        raise Fault(400, f"字段 {field} 不得包含密钥、本机路径或私有凭据")
    return text


def _clean_str_list(
    value: Any,
    field: str,
    *,
    max_items: int = 16,
    item_limit: int = 64,
    allow_empty: bool = True,
) -> list[str]:
    if value is None:
        if allow_empty:
            return []
        raise Fault(400, f"字段 {field} 不能为空列表")
    if not isinstance(value, list):
        raise Fault(400, f"字段 {field} 须为字符串数组")
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise Fault(400, f"字段 {field} 中的元素须为字符串")
        cleaned = item.strip()
        if not cleaned:
            continue
        if len(cleaned) > item_limit:
            raise Fault(400, f"字段 {field} 单项长度超过上限（{item_limit}）")
        if PRIVATE_MATERIAL.search(cleaned):
            raise Fault(400, f"字段 {field} 不得包含密钥、本机路径或私有凭据")
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
        if len(out) > max_items:
            raise Fault(400, f"字段 {field} 最多包含 {max_items} 项")
    if not allow_empty and not out:
        raise Fault(400, f"字段 {field} 至少需要一项")
    return out


def _clean_visual_preset(value: Any, *, default: str = "knight") -> str:
    if value in (None, ""):
        return default
    if not isinstance(value, str):
        raise Fault(400, "visual_preset 须为字符串")
    cleaned = value.strip().lower()
    if cleaned not in VISUAL_PRESETS:
        raise Fault(400, f"visual_preset 须为 {', '.join(VISUAL_PRESETS)} 之一")
    return cleaned


def _clean_accent_tone(value: Any, *, default: str = "cobalt") -> str:
    if value in (None, ""):
        return default
    if not isinstance(value, str):
        raise Fault(400, "accent_tone 须为字符串")
    cleaned = value.strip().lower()
    if cleaned not in ACCENT_TONES:
        raise Fault(400, f"accent_tone 须为 {', '.join(sorted(ACCENT_TONES))} 之一")
    return cleaned


def _clean_execution_mode(value: Any, *, default: str = "local_cli") -> str:
    if value in (None, ""):
        return default
    if not isinstance(value, str):
        raise Fault(400, "execution_mode 须为字符串")
    cleaned = value.strip().lower()
    if cleaned not in EXECUTION_MODES:
        raise Fault(400, f"execution_mode 须为 {', '.join(sorted(EXECUTION_MODES))} 之一")
    return cleaned


def _clean_adapter(value: Any, *, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise Fault(400, "adapter 须为字符串")
    cleaned = value.strip().lower()
    if not ADAPTER_RE.fullmatch(cleaned):
        raise Fault(400, "adapter 仅支持小写字母、数字、下划线或连字符（最长 32 位）")
    return cleaned


def _clean_node_id(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise Fault(400, "node_id 须为字符串")
    cleaned = value.strip().lower()
    if not NODE_ID_RE.fullmatch(cleaned):
        raise Fault(400, "node_id 须为 2-48 位小写字母、数字、点、下划线或连字符")
    return cleaned


def _clean_origin_type(value: Any, *, default: str | None = None) -> str | None:
    if value in (None, ""):
        return default
    if not isinstance(value, str):
        raise Fault(400, "origin_type 须为字符串")
    cleaned = value.strip().lower()
    if cleaned not in ORIGIN_TYPES:
        raise Fault(400, f"origin_type 须为 {', '.join(sorted(ORIGIN_TYPES))} 之一")
    return cleaned


def normalize_connection_mode(raw: Any, *, default: str = "") -> str:
    if not isinstance(raw, str):
        return default
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    if cleaned in CONNECTION_MODES:
        return cleaned
    return _CONNECTION_MODE_ALIASES.get(cleaned, default)


def _clean_connection_mode(value: Any, *, default: str | None = None) -> str | None:
    if value in (None, ""):
        return default
    if not isinstance(value, str):
        raise Fault(400, "connection_mode 须为字符串")
    normalized = normalize_connection_mode(value)
    if not normalized:
        raise Fault(400, f"connection_mode 须为 {', '.join(sorted(CONNECTION_MODES))} 之一")
    return normalized


def resolve_local_node_id(
    *,
    server: Any = None,
    state_dir: str | Path | None = None,
    form_id: str | None = None,
) -> str:
    """Deterministically resolve the non-empty local Avalon node_id (never returns None or empty)."""
    explicit = str(
        (getattr(server, "node_id", None) if server is not None else None)
        or os.environ.get("AVALON_NODE_ID", "")
    ).strip().lower()
    if explicit and NODE_ID_RE.fullmatch(explicit):
        return explicit
    raw_form = str(
        form_id
        or (getattr(server, "saber_form", None) if server is not None else None)
        or os.environ.get("AVALON_SABER_FORM", "knight")
    ).strip().lower()
    if not FORM_ID_RE.fullmatch(raw_form):
        raw_form = "knight"
    os_fallback = "windows" if os.name == "nt" else ("macos" if sys.platform == "darwin" else "linux")
    raw_host = re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().lower()).strip("-")[:20] or os_fallback
    candidate = f"{raw_host}-{raw_form}"[:48]
    if NODE_ID_RE.fullmatch(candidate):
        return candidate
    return f"{os_fallback}-{raw_form}"[:48]


def _row_field(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        keys = row.keys()
        if key in keys:
            return row[key]
    except Exception:
        pass
    return default


def is_cloud_member_hint(
    actor_id: str,
    info: dict[str, Any] | None = None,
    *,
    row: Any = None,
) -> bool:
    """Return True when an identity/row deterministically represents a cloud agent (e.g. muse or 云端)."""
    aid = str(actor_id or "").strip().lower()
    src_info = info if isinstance(info, dict) else {}
    if aid in CLOUD_ACTOR_IDS:
        return True
    if src_info.get("cloud") is True or src_info.get("is_cloud") is True:
        return True
    for raw_nid in (
        src_info.get("host_node_id"),
        _row_field(row, "host_node_id"),
        src_info.get("node_id"),
        _row_field(row, "node_id"),
    ):
        if str(raw_nid or "").strip().lower() == CLOUD_HOST_NODE_ID:
            return True
    raw_origin = str(src_info.get("origin_type") or _row_field(row, "origin_type") or "").strip().lower()
    if raw_origin == "cloud":
        return True
    location_raw = str(src_info.get("location") or "").strip()
    location_low = location_raw.lower()
    if "云端" in location_raw or "cloud" in location_low or "muse" in location_low or "saas" in location_low:
        return True
    source_low = str(src_info.get("source") or "").strip().lower()
    if source_low in {"cloud", "cloud_api", "cloud_mailbox", "edge_relay", "edge_mcp", "oauth_mcp", "muse"}:
        return True
    adapter_low = str(src_info.get("adapter") or _row_field(row, "adapter") or "").strip().lower()
    if adapter_low in {"muse", "cloud", "cloud_api"}:
        return True
    raw_conn = str(src_info.get("connection_mode") or _row_field(row, "connection_mode") or "").strip().lower()
    if normalize_connection_mode(raw_conn) == "cloud_api":
        return True
    exec_mode = str(src_info.get("execution_mode") or _row_field(row, "execution_mode") or "").strip().lower()
    has_local_install = (
        source_low == "auto-discovered"
        or adapter_low in _LOCAL_CLI_ADAPTERS
        or adapter_low in {"antigravity", "saber", "saber_adk"}
        or exec_mode == "saber_sidecar"
    )
    name_raw = str(src_info.get("name") or src_info.get("display_name") or _row_field(row, "display_name") or "")
    name_low = name_raw.lower()
    if not has_local_install and ("云端" in name_raw or "cloud" in name_low or "muse" in name_low):
        return True
    return False


def derive_member_metadata(
    actor_id: str,
    info: dict[str, Any] | None = None,
    *,
    row: Any = None,
    local_node_id: str | None = None,
) -> dict[str, str]:
    """Deterministically derive `(origin_type, host_node_id, connection_mode, canonical_address)`.

    Backward-compatible with legacy `identities.json` entries lacking explicit `origin_type`.
    Guarantees `host_node_id` is never None or empty.
    """
    aid = str(actor_id or "").strip().lower()
    src_info = info if isinstance(info, dict) else {}
    eff_local = str(local_node_id or "").strip().lower()
    if not eff_local or not NODE_ID_RE.fullmatch(eff_local):
        eff_local = resolve_local_node_id()

    raw_origin = str(src_info.get("origin_type") or _row_field(row, "origin_type") or "").strip().lower()
    raw_host_node = str(src_info.get("host_node_id") or _row_field(row, "host_node_id") or "").strip().lower()
    raw_node = str(src_info.get("node_id") or _row_field(row, "node_id") or "").strip().lower()
    raw_conn = str(src_info.get("connection_mode") or _row_field(row, "connection_mode") or "").strip().lower()
    exec_mode = str(src_info.get("execution_mode") or _row_field(row, "execution_mode") or "").strip().lower()
    adapter = str(src_info.get("adapter") or _row_field(row, "adapter") or "").strip().lower()
    source = str(src_info.get("source") or "").strip().lower()
    location_raw = str(src_info.get("location") or "").strip()
    location_low = location_raw.lower()
    role = str(src_info.get("role") or "agent").strip().lower()

    has_pairing = bool(
        src_info.get("pairing_status")
        or ("lan_deadline" in src_info)
        or src_info.get("lan_revision")
    )
    remote_node_hint = ""
    for cand in (raw_host_node, raw_node, str(src_info.get("peer_node_id") or "").strip().lower(), str(src_info.get("remote_node_id") or "").strip().lower()):
        if cand and cand != CLOUD_HOST_NODE_ID and cand != eff_local and NODE_ID_RE.fullmatch(cand):
            remote_node_hint = cand
            break

    # 1. Deterministic origin_type classification
    if has_pairing:
        origin_type = "federated"
    elif raw_origin in ORIGIN_TYPES:
        origin_type = raw_origin
    elif exec_mode == "remote_spoke" or source in {"federated", "remote", "paired", "spoke", "peer"}:
        origin_type = "federated"
    elif remote_node_hint:
        origin_type = "federated"
    elif is_cloud_member_hint(aid, src_info, row=row):
        origin_type = "cloud"
    elif location_low in {"remote", "lan", "tailscale", "federated", "远端", "跨机"} and source not in {"local", "auto-discovered"}:
        origin_type = "federated"
    else:
        origin_type = "local"

    # 2. Deterministic non-null host_node_id
    if origin_type == "cloud":
        host_node_id = CLOUD_HOST_NODE_ID
    elif origin_type == "local":
        host_node_id = eff_local
    else:
        if remote_node_hint:
            host_node_id = remote_node_hint
        elif aid and NODE_ID_RE.fullmatch(aid):
            host_node_id = aid
        else:
            host_node_id = "federated"

    # 3. Deterministic connection_mode in CONNECTION_MODES
    norm_conn = normalize_connection_mode(raw_conn)
    if norm_conn:
        connection_mode = norm_conn
    elif origin_type == "cloud":
        if exec_mode == "mcp_external" or source in {"mcp", "mcp_http", "edge_mcp", "oauth_mcp"}:
            connection_mode = "mcp_http"
        else:
            connection_mode = "cloud_api"
    elif origin_type == "federated":
        if exec_mode == "mcp_external" or source in {"mcp", "mcp_http"}:
            connection_mode = "mcp_http"
        elif has_pairing or src_info.get("pairing_policy") or src_info.get("bound_task"):
            connection_mode = "worker_poll"
        else:
            connection_mode = "pull_only"
    else:
        if role == "user":
            connection_mode = "pull_only"
        elif aid == "saber" or exec_mode == "saber_sidecar" or adapter in {"saber", "saber_adk"}:
            connection_mode = "saber_sidecar"
        elif aid in {"antigravity", "agy"} or adapter == "antigravity":
            connection_mode = "mcp_stdio"
        elif exec_mode == "mcp_external" or source in {"mcp_http", "edge_mcp"}:
            connection_mode = "mcp_http"
        elif source in {"mcp", "mcp_stdio"}:
            connection_mode = "mcp_stdio"
        elif adapter in _LOCAL_CLI_ADAPTERS or aid in _LOCAL_CLI_ACTOR_IDS or exec_mode == "local_cli":
            connection_mode = "worker_poll"
        else:
            connection_mode = "pull_only"

    canonical_address = f"{aid}@{host_node_id}" if aid else ""
    return {
        "origin_type": origin_type,
        "host_node_id": host_node_id,
        "connection_mode": connection_mode,
        "canonical_address": canonical_address,
    }


def enrich_identity_entry(
    actor_id: str,
    info: dict[str, Any],
    *,
    local_node_id: str | None = None,
    row: Any = None,
) -> dict[str, Any]:
    """Return a shallow copy of an identity dict enriched with origin_type, host_node_id, connection_mode."""
    out = dict(info) if isinstance(info, dict) else {}
    meta = derive_member_metadata(actor_id, out, row=row, local_node_id=local_node_id)
    out["origin_type"] = meta["origin_type"]
    out["host_node_id"] = meta["host_node_id"]
    if not out.get("node_id"):
        out["node_id"] = meta["host_node_id"]
    out["connection_mode"] = meta["connection_mode"]
    out["canonical_address"] = meta["canonical_address"]
    return out


def _infer_legacy_profile(actor_id: str, info: dict[str, Any]) -> dict[str, Any]:
    defaults = {
        "saber": ("knight", "cobalt", "saber_sidecar", "个人统筹指挥官",
                  "作为独立第三方个人统筹指挥官，负责任务拆解、圆桌主持与第三方交付核验。",
                  ["任务统筹", "圆桌主持", "交付核验"]),
        "backend": ("scholar", "teal", "local_cli", "后端架构协作者",
                    "负责服务端架构设计、接口开发与核心测试验证。",
                    ["后端开发", "接口设计", "测试验证"]),
        "expert": ("poet", "amber", "local_cli", "跨端对话与洞察成员",
                 "负责跨端情报整理、协同提案与结构化讨论反馈。",
                 ["需求梳理", "圆桌研讨", "结论沉淀"]),
        "frontend": ("traveler", "gold", "local_cli", "前端与跨端协作者",
                     "负责界面交互构建、跨端联调与视觉规范落地。",
                     ["前端界面", "跨端联调", "体验优化"]),
        "guest": ("explorer", "emerald", "mcp_external", "外部受邀协作者",
                  "在机主单任务或限定授权范围内协同参与调研与核验。",
                  ["只读核验", "受限协作"]),
    }
    if actor_id in defaults:
        vp, tone, mode, role_title, prompt, caps = defaults[actor_id]
    else:
        vp = "traveler" if info.get("pairing_status") or "lan_deadline" in info else "knight"
        tone = _PRESET_DEFAULT_TONE.get(vp, "cobalt")
        if info.get("pairing_status") or "lan_deadline" in info:
            mode = "remote_spoke"
        elif info.get("source") == "mcp":
            mode = "mcp_external"
        else:
            mode = "local_cli"
        role_title = "统筹指挥官" if info.get("coordinator") else "协作成员"
        name = str(info.get("name") or actor_id)
        prompt = f"Avalon 协作成员 {name}（{role_title}）。"
        caps = ["跨端协作", "任务执行"]
    return {
        "visual_preset": vp,
        "accent_tone": tone,
        "execution_mode": mode,
        "role_title": role_title,
        "persona_prompt": prompt,
        "capabilities": list(caps),
    }


def _safe_json_list(raw: Any, fallback: list[str] | None = None) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if str(x).strip()]
        except ValueError:
            pass
    return list(fallback or ())


class MemberRegistry:
    """SQLite-backed custom member & persona registry synchronized with identities.json and tokens/<id>."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        state_dir: str | Path | None = None,
        local_node_id: str | None = None,
    ) -> None:
        self.db_path: str | Path = ":memory:" if str(db_path) == ":memory:" else Path(db_path)
        self.state_dir: Path | None = (
            Path(state_dir)
            if state_dir is not None
            else (self.db_path.parent if str(self.db_path) != ":memory:" else None)
        )
        self._explicit_local_node_id: str | None = _clean_node_id(local_node_id) if local_node_id else None
        self._lock = threading.Lock()
        self._mem_conn: sqlite3.Connection | None = None
        if isinstance(self.db_path, Path):
            ensure_private_dir(self.db_path.parent, parents=True, exist_ok=True)
            with closing(self._connect(set_journal=True)) as conn:
                self._init_schema(conn)
        else:
            conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            configure_connection(conn, ":memory:", timeout_ms=10000, set_journal=True)
            self._init_schema(conn)
            self._mem_conn = conn

    def _effective_local_node_id(self, local_node_id: str | None = None) -> str:
        if local_node_id:
            cleaned = str(local_node_id).strip().lower()
            if NODE_ID_RE.fullmatch(cleaned):
                return cleaned
        if self._explicit_local_node_id:
            return self._explicit_local_node_id
        return resolve_local_node_id(state_dir=self.state_dir)

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(SCHEMA)
        existing = {r[1] for r in conn.execute("PRAGMA table_info(avalon_members)")}
        missing = [(col, col_def) for col, col_def in _AVALON_MEMBER_COLUMNS if col not in existing]
        if missing:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                now_cols = {r[1] for r in conn.execute("PRAGMA table_info(avalon_members)")}
                for col, col_def in missing:
                    if col not in now_cols:
                        conn.execute(f"ALTER TABLE avalon_members ADD COLUMN {col} {col_def}")

    def _connect(self, *, set_journal: bool = False) -> sqlite3.Connection:
        if self._mem_conn is not None:
            return self._mem_conn
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        configure_connection(conn, self.db_path, timeout_ms=10000, set_journal=set_journal)
        return conn

    def _close_conn(self, conn: sqlite3.Connection) -> None:
        if conn is not self._mem_conn:
            conn.close()

    def _identities_path(self) -> Path | None:
        if self.state_dir is None:
            return None
        return self.state_dir / "identities.json"

    def _read_identities_file(self) -> dict[str, Any]:
        path = self._identities_path()
        if path is None or not path.exists():
            return {}
        if path.is_symlink():
            raise Fault(400, "拒绝通过符号链接读取 identities.json")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Fault(500, f"读取 identities.json 失败：{type(exc).__name__}") from None
        return raw if isinstance(raw, dict) else {}

    def _atomic_write_identities(self, identities: dict[str, Any]) -> None:
        path = self._identities_path()
        if path is None:
            return
        if path.is_symlink():
            raise Fault(400, "拒绝通过符号链接写入 identities.json")
        ensure_private_dir(path.parent, parents=True, exist_ok=True)
        payload = (json.dumps(identities, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".identities-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            ensure_private_file_permissions(tmp_name, 0o600)
            atomic_replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _issue_token_if_missing(self, member_id: str) -> tuple[str, Path | None]:
        if self.state_dir is None:
            return "", None
        tokens_dir = ensure_private_dir(self.state_dir / "tokens", parents=True, exist_ok=True)
        tok_path = tokens_dir / member_id
        if tok_path.is_symlink():
            raise Fault(400, "拒绝通过符号链接写入成员令牌")
        if tok_path.is_file():
            token = tok_path.read_text(encoding="utf-8").strip()
            if len(token) < 24:
                raise Fault(500, f"已有成员令牌不完整：{member_id}")
            return hashlib.sha256(token.encode("utf-8")).hexdigest(), None
        token = secrets.token_urlsafe(32)
        fd = os.open(tok_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(token + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            ensure_private_file_permissions(tok_path, 0o600)
        except BaseException:
            try:
                os.unlink(tok_path)
            except OSError:
                pass
            raise
        return hashlib.sha256(token.encode("utf-8")).hexdigest(), tok_path

    @staticmethod
    def list_presets() -> list[dict[str, Any]]:
        return [copy.deepcopy(item) for item in BUILTIN_PRESETS]

    @staticmethod
    def _row_to_dict(
        row: sqlite3.Row,
        ident: dict[str, Any] | None = None,
        *,
        local_node_id: str | None = None,
    ) -> dict[str, Any]:
        ident = ident or {}
        caps = _safe_json_list(row["capabilities_json"])
        scopes = _safe_json_list(row["scopes_json"], fallback=["demo"])
        archived = bool(row["archived"]) or is_archived(ident)
        vp = str(row["visual_preset"] or "knight")
        if vp not in VISUAL_PRESETS:
            vp = "knight"
        member_id = str(row["id"])
        row_keys = row.keys() if hasattr(row, "keys") else ()
        principal = (row["principal_actor"] if "principal_actor" in row_keys else None) or ident.get("principal_actor") or None
        raw_scopes = ident["scopes"] if "scopes" in ident else scopes
        meta = derive_member_metadata(member_id, ident, row=row, local_node_id=local_node_id)
        return {
            "id": member_id,
            "form_id": member_id if FORM_ID_RE.fullmatch(member_id) else vp,
            "display_name": str(row["display_name"] or ident.get("name") or member_id),
            "role_title": str(row["role_title"] or ""),
            "persona_prompt": str(row["persona_prompt"] or ""),
            "capabilities": caps,
            "visual_preset": vp,
            "accent_tone": str(row["accent_tone"] or _PRESET_DEFAULT_TONE.get(vp, "cobalt")),
            "execution_mode": str(row["execution_mode"] or "local_cli"),
            "adapter": str(row["adapter"] or ident.get("adapter") or ""),
            "scopes": [str(s) for s in raw_scopes],
            "coordinator": bool(row["coordinator"]) or bool(ident.get("coordinator")),
            "is_preset": bool(row["is_preset"]),
            "is_custom": not bool(row["is_preset"]),
            "archived": archived,
            "node_id": meta["host_node_id"],
            "origin_type": meta["origin_type"],
            "host_node_id": meta["host_node_id"],
            "connection_mode": meta["connection_mode"],
            "canonical_address": meta["canonical_address"],
            "principal_actor": principal,
            "has_token": bool(ident.get("token_hash")),
            "location": str(ident.get("location") or ("Remote" if row["execution_mode"] == "remote_spoke" else _default_host_location())),
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    @staticmethod
    def _synth_from_identity(
        actor_id: str,
        info: dict[str, Any],
        *,
        local_node_id: str | None = None,
    ) -> dict[str, Any]:
        inferred = _infer_legacy_profile(actor_id, info)
        vp = inferred["visual_preset"]
        meta = derive_member_metadata(actor_id, info, local_node_id=local_node_id)
        return {
            "id": actor_id,
            "form_id": actor_id if FORM_ID_RE.fullmatch(actor_id) else vp,
            "display_name": str(info.get("name") or actor_id),
            "role_title": inferred["role_title"],
            "persona_prompt": inferred["persona_prompt"],
            "capabilities": inferred["capabilities"],
            "visual_preset": vp,
            "accent_tone": inferred["accent_tone"],
            "execution_mode": inferred["execution_mode"],
            "adapter": str(info.get("adapter") or ""),
            "scopes": [str(s) for s in info.get("scopes", ["demo"])],
            "coordinator": bool(info.get("coordinator")),
            "is_preset": False,
            "is_custom": False,
            "archived": is_archived(info),
            "node_id": meta["host_node_id"],
            "origin_type": meta["origin_type"],
            "host_node_id": meta["host_node_id"],
            "connection_mode": meta["connection_mode"],
            "canonical_address": meta["canonical_address"],
            "principal_actor": info.get("principal_actor") or None,
            "has_token": bool(info.get("token_hash")),
            "location": str(info.get("location") or _default_host_location()),
            "created_at": "",
            "updated_at": "",
        }

    def list_members(
        self,
        *,
        include_archived: bool = True,
        identities_map: dict[str, Any] | None = None,
        local_node_id: str | None = None,
    ) -> list[dict[str, Any]]:
        ids = identities_map if identities_map is not None else self._read_identities_file()
        eff_local = self._effective_local_node_id(local_node_id)
        conn = self._connect(set_journal=False)
        try:
            rows = conn.execute(
                "SELECT * FROM avalon_members ORDER BY is_preset DESC, created_at ASC, id ASC"
            ).fetchall()
        finally:
            self._close_conn(conn)

        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for row in rows:
            mid = str(row["id"])
            seen.add(mid)
            ident = ids.get(mid) if isinstance(ids.get(mid), dict) else None
            item = self._row_to_dict(row, ident=ident, local_node_id=eff_local)
            if not include_archived and item["archived"]:
                continue
            out.append(item)

        for actor_id, info in ids.items():
            if actor_id in seen or not isinstance(info, dict):
                continue
            if info.get("role", "agent") != "agent":
                continue
            item = self._synth_from_identity(actor_id, info, local_node_id=eff_local)
            if not include_archived and item["archived"]:
                continue
            out.append(item)
        return out

    def by_id(
        self,
        *,
        identities_map: dict[str, Any] | None = None,
        local_node_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        return {
            m["id"]: m
            for m in self.list_members(
                include_archived=True,
                identities_map=identities_map,
                local_node_id=local_node_id,
            )
        }

    def get_member(
        self,
        member_id: str,
        *,
        identities_map: dict[str, Any] | None = None,
        local_node_id: str | None = None,
    ) -> dict[str, Any] | None:
        return self.by_id(
            identities_map=identities_map,
            local_node_id=local_node_id,
        ).get(str(member_id or "").strip())

    def export_public_catalog(
        self,
        *,
        include_archived: bool = False,
        identities_map: dict[str, Any] | None = None,
        local_node_id: str | None = None,
    ) -> dict[str, Any]:
        members_out: list[dict[str, Any]] = []
        for m in self.list_members(
            include_archived=include_archived,
            identities_map=identities_map,
            local_node_id=local_node_id,
        ):
            entry = {
                "id": m["id"],
                "form_id": m["form_id"],
                "display_name": m["display_name"],
                "role_title": m["role_title"],
                "persona_prompt": m["persona_prompt"],
                "capabilities": list(m["capabilities"]),
                "visual_preset": m["visual_preset"],
                "accent_tone": m["accent_tone"],
                "execution_mode": m["execution_mode"],
                "adapter": m["adapter"],
                "coordinator": bool(m["coordinator"]),
                "is_preset": bool(m["is_preset"]),
                "is_custom": bool(m["is_custom"]),
                "archived": bool(m["archived"]),
                "node_id": m.get("node_id"),
                "origin_type": m.get("origin_type"),
                "host_node_id": m.get("host_node_id"),
                "connection_mode": m.get("connection_mode"),
                "canonical_address": m.get("canonical_address"),
            }
            # Defensive secret/path scrub before any cross-machine export
            serialized = json.dumps(entry, ensure_ascii=False)
            if not PRIVATE_MATERIAL.search(serialized):
                members_out.append(entry)
        return {
            "schema": "avalon.personas.v1",
            "max_federated_nodes": get_max_federated_nodes(),
            "presets": self.list_presets(),
            "members": members_out,
        }

    def _default_scopes(self, ids: dict[str, Any]) -> list[str]:
        for info in ids.values():
            if isinstance(info, dict) and info.get("is_owner") is True and info.get("scopes"):
                cleaned = [str(s) for s in info["scopes"] if str(s).strip()]
                if cleaned:
                    return cleaned
        for info in ids.values():
            if (
                isinstance(info, dict)
                and info.get("role") == "user"
                and info.get("member_kind") != "collaborator"
                and info.get("is_owner") is not False
                and info.get("scopes")
            ):
                cleaned = [str(s) for s in info["scopes"] if str(s).strip()]
                if cleaned:
                    return cleaned
        return ["demo"]

    def _backfill_row_locked(
        self,
        conn: sqlite3.Connection,
        member_id: str,
        info: dict[str, Any],
        now: str,
    ) -> sqlite3.Row:
        inferred = _infer_legacy_profile(member_id, info)
        scopes = [str(s) for s in info.get("scopes", ["demo"]) if str(s).strip()]
        if "scopes" not in info and not scopes:
            scopes = ["demo"]
        eff_local = self._effective_local_node_id()
        meta = derive_member_metadata(member_id, info, local_node_id=eff_local)
        conn.execute(
            """
            INSERT INTO avalon_members(
                id, display_name, role_title, persona_prompt, capabilities_json,
                visual_preset, accent_tone, execution_mode, adapter, scopes_json,
                coordinator, is_preset, archived, node_id, principal_actor,
                origin_type, host_node_id, connection_mode, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, ?, ?, ?)
            """,
            (
                member_id,
                str(info.get("name") or member_id)[:80],
                inferred["role_title"],
                inferred["persona_prompt"],
                json.dumps(inferred["capabilities"], ensure_ascii=False),
                inferred["visual_preset"],
                inferred["accent_tone"],
                inferred["execution_mode"],
                str(info.get("adapter") or ""),
                json.dumps(scopes, ensure_ascii=False),
                1 if info.get("coordinator") else 0,
                1 if is_archived(info) else 0,
                info.get("principal_actor") or None,
                meta["origin_type"],
                meta["host_node_id"],
                meta["connection_mode"],
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM avalon_members WHERE id=?", (member_id,)).fetchone()
        assert row is not None
        return row

    def create_member(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise Fault(400, "请求须为 JSON 对象")
        allowed = {
            "id", "display_name", "role_title", "persona_prompt", "capabilities",
            "visual_preset", "accent_tone", "execution_mode", "adapter",
            "scopes", "coordinator", "node_id", "location", "key",
            "origin_type", "host_node_id", "connection_mode",
        }
        unknown = set(data) - allowed
        if unknown:
            raise Fault(400, f"包含未允许字段：{', '.join(sorted(unknown))}")

        member_id = validate_member_id(data.get("id"))
        display_name = _clean_public_text(data.get("display_name"), "display_name", required=True, limit=80)
        visual_preset = _clean_visual_preset(data.get("visual_preset"), default="knight")
        preset_meta = BUILTIN_PRESET_MAP[visual_preset]
        accent_tone = _clean_accent_tone(
            data.get("accent_tone"),
            default=_PRESET_DEFAULT_TONE.get(visual_preset, "cobalt"),
        )
        role_title = _clean_public_text(
            data.get("role_title"),
            "role_title",
            required=False,
            limit=80,
            default=preset_meta["role_title"],
        ) or preset_meta["role_title"]
        persona_prompt = _clean_public_text(
            data.get("persona_prompt"),
            "persona_prompt",
            required=False,
            limit=2000,
            default=f"你是 Avalon 协作成员 {display_name}（{role_title}）。{preset_meta['persona_prompt']}",
        ) or f"你是 Avalon 协作成员 {display_name}（{role_title}）。"
        capabilities = _clean_str_list(data.get("capabilities"), "capabilities", max_items=16, item_limit=64)
        execution_mode = _clean_execution_mode(data.get("execution_mode"), default="local_cli")
        adapter = _clean_adapter(data.get("adapter"), default="")
        coordinator_raw = data.get("coordinator", False)
        if type(coordinator_raw) is not bool:
            raise Fault(400, "coordinator 须为布尔值")
        node_id = _clean_node_id(data.get("node_id"))
        explicit_origin = _clean_origin_type(data.get("origin_type"), default=None)
        explicit_host_node = _clean_node_id(data.get("host_node_id"))
        explicit_conn_mode = _clean_connection_mode(data.get("connection_mode"), default=None)
        default_loc = (
            "云端"
            if explicit_origin == "cloud"
            else ("Remote" if execution_mode == "remote_spoke" or explicit_origin == "federated" else _default_host_location())
        )
        location = _clean_public_text(data.get("location"), "location", required=False, limit=48, default=default_loc) or default_loc
        eff_local = self._effective_local_node_id()
        meta = derive_member_metadata(
            member_id,
            {
                "name": display_name,
                "location": location,
                "role": "agent",
                "execution_mode": execution_mode,
                "adapter": adapter,
                "origin_type": explicit_origin or "",
                "host_node_id": explicit_host_node or "",
                "node_id": node_id or "",
                "connection_mode": explicit_conn_mode or "",
            },
            local_node_id=eff_local,
        )
        final_origin = meta["origin_type"]
        final_host_node = meta["host_node_id"]
        final_conn_mode = meta["connection_mode"]

        explicit_scopes = (
            _clean_str_list(data.get("scopes"), "scopes", max_items=16, item_limit=64, allow_empty=False)
            if "scopes" in data and data.get("scopes") is not None
            else None
        )

        with self._lock:
            ids = self._read_identities_file()
            id_file_exists = bool(self._identities_path() and self._identities_path().exists())
            if member_id in ids:
                raise Fault(409, "该成员标识已存在")
            scopes = explicit_scopes or self._default_scopes(ids)
            now = timestamp()
            created_tok: Path | None = None
            conn = self._connect(set_journal=False)
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if conn.execute("SELECT 1 FROM avalon_members WHERE id=?", (member_id,)).fetchone():
                        raise Fault(409, "该成员标识已存在")
                    token_hash = ""
                    if id_file_exists:
                        token_hash, created_tok = self._issue_token_if_missing(member_id)
                    conn.execute(
                        """
                        INSERT INTO avalon_members(
                            id, display_name, role_title, persona_prompt, capabilities_json,
                            visual_preset, accent_tone, execution_mode, adapter, scopes_json,
                            coordinator, is_preset, archived, node_id,
                            origin_type, host_node_id, connection_mode, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            member_id,
                            display_name,
                            role_title,
                            persona_prompt,
                            json.dumps(capabilities, ensure_ascii=False),
                            visual_preset,
                            accent_tone,
                            execution_mode,
                            adapter,
                            json.dumps(scopes, ensure_ascii=False),
                            1 if coordinator_raw else 0,
                            node_id,
                            final_origin,
                            final_host_node,
                            final_conn_mode,
                            now,
                            now,
                        ),
                    )
                    if id_file_exists:
                        entry: dict[str, Any] = {
                            "name": display_name,
                            "location": location,
                            "role": "agent",
                            "scopes": scopes,
                            "can_initiate": True,
                            "origin_type": final_origin,
                            "host_node_id": final_host_node,
                            "connection_mode": final_conn_mode,
                        }
                        if coordinator_raw:
                            entry["coordinator"] = True
                        if adapter:
                            entry["adapter"] = adapter
                        if token_hash:
                            entry["token_hash"] = token_hash
                        ids[member_id] = entry
                        self._atomic_write_identities(ids)
                row = conn.execute("SELECT * FROM avalon_members WHERE id=?", (member_id,)).fetchone()
                assert row is not None
                return self._row_to_dict(row, ident=ids.get(member_id), local_node_id=eff_local)
            except BaseException:
                if created_tok is not None:
                    try:
                        created_tok.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise
            finally:
                self._close_conn(conn)

    def update_member(self, member_id: str, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict) or not data:
            raise Fault(400, "请提交要更新的成员字段")
        raw_id = str(member_id or "").strip()
        if raw_id == "owner":
            raise Fault(403, "不能修改机主主账号")
        clean_id = validate_member_id(raw_id)
        allowed = {
            "display_name", "role_title", "persona_prompt", "capabilities",
            "visual_preset", "accent_tone", "execution_mode", "adapter",
            "scopes", "coordinator", "node_id", "location",
            "origin_type", "host_node_id", "connection_mode",
        }
        unknown = set(data) - allowed
        if unknown:
            raise Fault(400, f"包含未允许更新字段：{', '.join(sorted(unknown))}")

        with self._lock:
            ids = self._read_identities_file()
            id_file_exists = bool(self._identities_path() and self._identities_path().exists())
            ident = ids.get(clean_id)
            if isinstance(ident, dict) and ident.get("role") == "user":
                raise Fault(403, "不能修改用户主账号")

            now = timestamp()
            eff_local = self._effective_local_node_id()
            conn = self._connect(set_journal=False)
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT * FROM avalon_members WHERE id=?", (clean_id,)).fetchone()
                    if row is None:
                        if not isinstance(ident, dict):
                            raise Fault(404, "找不到该成员")
                        row = self._backfill_row_locked(conn, clean_id, ident, now)

                    current = self._row_to_dict(row, ident=ident, local_node_id=eff_local)
                    display_name = (
                        _clean_public_text(data["display_name"], "display_name", required=True, limit=80)
                        if "display_name" in data
                        else current["display_name"]
                    )
                    role_title = (
                        _clean_public_text(data["role_title"], "role_title", required=True, limit=80)
                        if "role_title" in data
                        else current["role_title"]
                    )
                    persona_prompt = (
                        _clean_public_text(data["persona_prompt"], "persona_prompt", required=True, limit=2000)
                        if "persona_prompt" in data
                        else current["persona_prompt"]
                    )
                    capabilities = (
                        _clean_str_list(data["capabilities"], "capabilities", max_items=16, item_limit=64)
                        if "capabilities" in data
                        else current["capabilities"]
                    )
                    visual_preset = (
                        _clean_visual_preset(data["visual_preset"], default=current["visual_preset"])
                        if "visual_preset" in data
                        else current["visual_preset"]
                    )
                    accent_tone = (
                        _clean_accent_tone(data["accent_tone"], default=current["accent_tone"])
                        if "accent_tone" in data
                        else current["accent_tone"]
                    )
                    execution_mode = (
                        _clean_execution_mode(data["execution_mode"], default=current["execution_mode"])
                        if "execution_mode" in data
                        else current["execution_mode"]
                    )
                    adapter = (
                        _clean_adapter(data["adapter"], default="")
                        if "adapter" in data
                        else current["adapter"]
                    )
                    scopes = (
                        _clean_str_list(data["scopes"], "scopes", max_items=16, item_limit=64, allow_empty=False)
                        if "scopes" in data
                        else current["scopes"]
                    )
                    if "coordinator" in data:
                        if type(data["coordinator"]) is not bool:
                            raise Fault(400, "coordinator 须为布尔值")
                        coordinator = data["coordinator"]
                    else:
                        coordinator = current["coordinator"]
                    # Preserve legacy SQLite node_id (NULL for local members unless explicitly pinned)
                    # so admin.prune_demo_members does not false-positive on local rows.
                    node_id = _clean_node_id(data["node_id"]) if "node_id" in data else (row["node_id"] or None)
                    location = (
                        _clean_public_text(data["location"], "location", required=True, limit=48)
                        if "location" in data
                        else current["location"]
                    )
                    explicit_origin = (
                        _clean_origin_type(data["origin_type"], default=None)
                        if "origin_type" in data
                        else (_row_field(row, "origin_type") or (ident.get("origin_type") if isinstance(ident, dict) else ""))
                    )
                    explicit_host_node = (
                        _clean_node_id(data["host_node_id"])
                        if "host_node_id" in data
                        else (_row_field(row, "host_node_id") or (ident.get("host_node_id") if isinstance(ident, dict) else ""))
                    )
                    explicit_conn_mode = (
                        _clean_connection_mode(data["connection_mode"], default=None)
                        if "connection_mode" in data
                        else (_row_field(row, "connection_mode") or (ident.get("connection_mode") if isinstance(ident, dict) else ""))
                    )
                    meta = derive_member_metadata(
                        clean_id,
                        {
                            **(ident if isinstance(ident, dict) else {}),
                            "name": display_name,
                            "location": location,
                            "role": "agent",
                            "execution_mode": execution_mode,
                            "adapter": adapter,
                            "origin_type": explicit_origin or "",
                            "host_node_id": explicit_host_node or "",
                            "node_id": node_id or "",
                            "connection_mode": explicit_conn_mode or "",
                        },
                        local_node_id=eff_local,
                    )
                    final_origin = meta["origin_type"]
                    final_host_node = meta["host_node_id"]
                    final_conn_mode = meta["connection_mode"]

                    conn.execute(
                        """
                        UPDATE avalon_members
                        SET display_name=?, role_title=?, persona_prompt=?, capabilities_json=?,
                            visual_preset=?, accent_tone=?, execution_mode=?, adapter=?,
                            scopes_json=?, coordinator=?, node_id=?,
                            origin_type=?, host_node_id=?, connection_mode=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            display_name,
                            role_title,
                            persona_prompt,
                            json.dumps(capabilities, ensure_ascii=False),
                            visual_preset,
                            accent_tone,
                            execution_mode,
                            adapter,
                            json.dumps(scopes, ensure_ascii=False),
                            1 if coordinator else 0,
                            node_id,
                            final_origin,
                            final_host_node,
                            final_conn_mode,
                            now,
                            clean_id,
                        ),
                    )
                    if id_file_exists and isinstance(ident, dict):
                        ident["name"] = display_name
                        ident["scopes"] = scopes
                        ident["location"] = location
                        ident["origin_type"] = final_origin
                        ident["host_node_id"] = final_host_node
                        ident["connection_mode"] = final_conn_mode
                        if coordinator:
                            ident["coordinator"] = True
                        else:
                            ident.pop("coordinator", None)
                        if adapter:
                            ident["adapter"] = adapter
                        elif "adapter" in data:
                            ident.pop("adapter", None)
                        ids[clean_id] = ident
                        self._atomic_write_identities(ids)
                updated = conn.execute("SELECT * FROM avalon_members WHERE id=?", (clean_id,)).fetchone()
                assert updated is not None
                return self._row_to_dict(updated, ident=ids.get(clean_id), local_node_id=eff_local)
            finally:
                self._close_conn(conn)

    def set_archived(self, member_id: str, archived: bool) -> dict[str, Any]:
        if type(archived) is not bool:
            raise Fault(400, "archived 须为布尔值")
        raw_id = str(member_id or "").strip()
        if raw_id == "owner":
            raise Fault(403, "不能归档机主主账号")
        clean_id = validate_member_id(raw_id)

        with self._lock:
            ids = self._read_identities_file()
            id_file_exists = bool(self._identities_path() and self._identities_path().exists())
            ident = ids.get(clean_id)
            if isinstance(ident, dict) and ident.get("role") == "user":
                raise Fault(403, "不能归档用户主账号")

            now = timestamp()
            eff_local = self._effective_local_node_id()
            conn = self._connect(set_journal=False)
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT * FROM avalon_members WHERE id=?", (clean_id,)).fetchone()
                    if row is None:
                        if not isinstance(ident, dict):
                            raise Fault(404, "找不到该成员")
                        row = self._backfill_row_locked(conn, clean_id, ident, now)

                    conn.execute(
                        "UPDATE avalon_members SET archived=?, updated_at=? WHERE id=?",
                        (1 if archived else 0, now, clean_id),
                    )
                    if id_file_exists and isinstance(ident, dict):
                        if archived:
                            ident["archived"] = True
                        else:
                            ident.pop("archived", None)
                        ids[clean_id] = ident
                        self._atomic_write_identities(ids)
                updated = conn.execute("SELECT * FROM avalon_members WHERE id=?", (clean_id,)).fetchone()
                assert updated is not None
                return self._row_to_dict(updated, ident=ids.get(clean_id), local_node_id=eff_local)
            finally:
                self._close_conn(conn)

    def sync_saber_persona(
        self,
        form_id: str,
        *,
        display_name: str = "",
        role_title: str = "",
        persona_prompt: str = "",
        visual_preset: str = "",
        capabilities: list[str] | None = None,
        node_id: str | None = None,
    ) -> dict[str, Any]:
        clean_form = validate_form_id(form_id, default="knight")
        preset_key = clean_form if clean_form in VISUAL_PRESETS else (
            visual_preset.strip().lower() if visual_preset and visual_preset.strip().lower() in VISUAL_PRESETS else "knight"
        )
        preset_meta = BUILTIN_PRESET_MAP[preset_key]
        eff_name = _clean_public_text(
            display_name or None,
            "display_name",
            required=False,
            limit=80,
            default=f"Saber ({clean_form})",
        ) or f"Saber ({clean_form})"
        eff_role = _clean_public_text(
            role_title or None,
            "role_title",
            required=False,
            limit=80,
            default=preset_meta["role_title"],
        ) or preset_meta["role_title"]
        eff_prompt = _clean_public_text(
            persona_prompt or None,
            "persona_prompt",
            required=False,
            limit=2000,
            default=preset_meta["persona_prompt"],
        ) or preset_meta["persona_prompt"]
        eff_caps = (
            _clean_str_list(capabilities, "capabilities", max_items=16, item_limit=64)
            if capabilities is not None
            else list(preset_meta["capabilities"])
        )
        eff_tone = _PRESET_DEFAULT_TONE.get(preset_key, "cobalt")
        eff_node = _clean_node_id(node_id) if node_id else None
        eff_local = self._effective_local_node_id(eff_node)
        eff_host_node = eff_node or eff_local

        with self._lock:
            ids = self._read_identities_file()
            scopes = self._default_scopes(ids)
            now = timestamp()
            conn = self._connect(set_journal=False)
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    prev = conn.execute("SELECT * FROM avalon_members WHERE id='saber'").fetchone()
                    final_name = (
                        _clean_public_text(display_name, "display_name", required=True, limit=80)
                        if display_name and display_name.strip()
                        else (prev["display_name"] if prev is not None else eff_name)
                    )
                    final_role = (
                        _clean_public_text(role_title, "role_title", required=True, limit=80)
                        if role_title and role_title.strip()
                        else (prev["role_title"] if prev is not None else eff_role)
                    )
                    final_prompt = (
                        _clean_public_text(persona_prompt, "persona_prompt", required=True, limit=2000)
                        if persona_prompt and persona_prompt.strip()
                        else (prev["persona_prompt"] if prev is not None else eff_prompt)
                    )
                    final_preset = (
                        visual_preset.strip().lower()
                        if visual_preset and visual_preset.strip().lower() in VISUAL_PRESETS
                        else (prev["visual_preset"] if prev is not None else preset_key)
                    )
                    final_tone = _PRESET_DEFAULT_TONE.get(final_preset, eff_tone)
                    final_caps_json = (
                        json.dumps(eff_caps, ensure_ascii=False)
                        if capabilities is not None
                        else (prev["capabilities_json"] if prev is not None else json.dumps(eff_caps, ensure_ascii=False))
                    )
                    conn.execute(
                        """
                        INSERT INTO avalon_members(
                            id, display_name, role_title, persona_prompt, capabilities_json,
                            visual_preset, accent_tone, execution_mode, adapter, scopes_json,
                            coordinator, is_preset, archived, node_id,
                            origin_type, host_node_id, connection_mode, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'saber_sidecar', 'saber_adk', ?, 1, 0, 0, ?, 'local', ?, 'saber_sidecar', ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            display_name=excluded.display_name,
                            role_title=excluded.role_title,
                            persona_prompt=excluded.persona_prompt,
                            capabilities_json=excluded.capabilities_json,
                            visual_preset=excluded.visual_preset,
                            accent_tone=excluded.accent_tone,
                            node_id=COALESCE(excluded.node_id, avalon_members.node_id),
                            origin_type='local',
                            host_node_id=excluded.host_node_id,
                            connection_mode='saber_sidecar',
                            updated_at=excluded.updated_at
                        """,
                        (
                            "saber",
                            final_name,
                            final_role,
                            final_prompt,
                            final_caps_json,
                            final_preset,
                            final_tone,
                            json.dumps(scopes, ensure_ascii=False),
                            eff_node,
                            eff_host_node,
                            now,
                            now,
                        ),
                    )
                row = conn.execute("SELECT * FROM avalon_members WHERE id='saber'").fetchone()
                assert row is not None
                return self._row_to_dict(row, ident=ids.get("saber"), local_node_id=eff_local)
            finally:
                self._close_conn(conn)


def _extract_catalog_entries(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        items: list[dict[str, Any]] = []
        for key in ("presets", "members"):
            bucket = raw.get(key)
            if isinstance(bucket, list):
                items.extend(x for x in bucket if isinstance(x, dict))
        if not items and ("id" in raw or "form_id" in raw or "display_name" in raw or "name" in raw):
            items.append(raw)
        return items
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    return []


def merge_local_personas(
    state_dir: str | Path,
    *,
    form_id: str,
    bundle_catalog: str | Path | None = None,
    persona_json: str = "",
    display_name: str = "",
    role_title: str = "",
    persona_prompt: str = "",
    visual_preset: str = "",
) -> dict[str, Any]:
    """Merge bundle/custom persona JSON and CLI overrides into `<state>/personas.json` (zero secrets)."""
    state = Path(state_dir)
    ensure_private_dir(state, parents=True, exist_ok=True)
    clean_form = validate_form_id(form_id, default="traveler")
    personas_path = state / "personas.json"
    if personas_path.is_symlink():
        raise Fault(400, "拒绝通过符号链接写入 personas.json")

    merged_by_id: dict[str, dict[str, Any]] = {
        p["id"]: copy.deepcopy(p) for p in BUILTIN_PRESETS
    }

    def _ingest_entry(entry: dict[str, Any], *, default_id: str | None = None) -> None:
        raw_id = str(entry.get("form_id") or entry.get("id") or default_id or "").strip().lower()
        if not raw_id or not FORM_ID_RE.fullmatch(raw_id):
            return
        vp = str(entry.get("visual_preset") or "").strip().lower()
        if vp not in VISUAL_PRESETS:
            vp = raw_id if raw_id in VISUAL_PRESETS else "knight"
        preset_meta = BUILTIN_PRESET_MAP[vp]
        item = {
            "id": raw_id,
            "form_id": raw_id,
            "display_name": _clean_public_text(
                entry.get("display_name") or entry.get("name"),
                "display_name",
                required=False,
                limit=80,
                default=preset_meta["display_name"],
            ) or preset_meta["display_name"],
            "role_title": _clean_public_text(
                entry.get("role_title") or entry.get("role") or entry.get("role_summary"),
                "role_title",
                required=False,
                limit=80,
                default=preset_meta["role_title"],
            ) or preset_meta["role_title"],
            "persona_prompt": _clean_public_text(
                entry.get("persona_prompt") or entry.get("persona") or entry.get("persona_focus"),
                "persona_prompt",
                required=False,
                limit=2000,
                default=preset_meta["persona_prompt"],
            ) or preset_meta["persona_prompt"],
            "capabilities": _clean_str_list(entry.get("capabilities"), "capabilities", max_items=16, item_limit=64),
            "visual_preset": vp,
            "accent_tone": _clean_accent_tone(
                entry.get("accent_tone"),
                default=_PRESET_DEFAULT_TONE.get(vp, "cobalt"),
            ),
            "is_preset": bool(entry.get("is_preset", raw_id in BUILTIN_PRESET_MAP)),
        }
        merged_by_id[raw_id] = item

    if personas_path.is_file():
        try:
            existing_raw = json.loads(personas_path.read_text(encoding="utf-8-sig"))
            for item in _extract_catalog_entries(existing_raw):
                _ingest_entry(item)
        except (OSError, ValueError):
            pass

    if bundle_catalog:
        cat_path = Path(bundle_catalog)
        if cat_path.is_file():
            try:
                cat_raw = json.loads(cat_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                raise Fault(400, f"bundle_catalog 格式无效：{exc}") from None
            for item in _extract_catalog_entries(cat_raw):
                _ingest_entry(item)

    if persona_json and persona_json.strip():
        raw_text = persona_json.strip()
        candidate_path = Path(raw_text)
        is_existing_file = False
        if not raw_text.startswith(("{", "[")):
            try:
                is_existing_file = candidate_path.is_file()
            except OSError:
                is_existing_file = False
        if is_existing_file:
            try:
                loaded = json.loads(candidate_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                raise Fault(400, f"PersonaJson 文件格式无效：{exc}") from None
        else:
            try:
                loaded = json.loads(raw_text)
            except ValueError as exc:
                raise Fault(400, f"PersonaJson 格式无效：{exc}") from None
        for item in _extract_catalog_entries(loaded):
            _ingest_entry(item, default_id=clean_form)

    if any((display_name, role_title, persona_prompt, visual_preset)) or clean_form not in merged_by_id:
        base = dict(merged_by_id.get(clean_form) or BUILTIN_PRESET_MAP.get(clean_form) or {})
        eff_vp = _clean_visual_preset(visual_preset or base.get("visual_preset"), default=(clean_form if clean_form in VISUAL_PRESETS else "knight"))
        preset_meta = BUILTIN_PRESET_MAP[eff_vp]
        base["id"] = clean_form
        base["form_id"] = clean_form
        base["visual_preset"] = eff_vp
        if display_name.strip():
            base["display_name"] = _clean_public_text(display_name, "display_name", limit=80)
        elif not base.get("display_name"):
            base["display_name"] = clean_form if clean_form not in BUILTIN_PRESET_MAP else preset_meta["display_name"]
        if role_title.strip():
            base["role_title"] = _clean_public_text(role_title, "role_title", limit=80)
        elif not base.get("role_title"):
            base["role_title"] = preset_meta["role_title"]
        if persona_prompt.strip():
            base["persona_prompt"] = _clean_public_text(persona_prompt, "persona_prompt", limit=2000)
        elif not base.get("persona_prompt"):
            base["persona_prompt"] = preset_meta["persona_prompt"]
        base["accent_tone"] = _PRESET_DEFAULT_TONE.get(eff_vp, "cobalt")
        base["is_preset"] = clean_form in BUILTIN_PRESET_MAP
        _ingest_entry(base, default_id=clean_form)

    catalog = {
        "schema": "avalon.personas.v1",
        "max_federated_nodes": get_max_federated_nodes(),
        "presets": [merged_by_id[p["id"]] for p in BUILTIN_PRESETS],
        "members": [
            v for k, v in merged_by_id.items()
            if k not in BUILTIN_PRESET_MAP or not v.get("is_preset", True)
        ],
    }
    payload = (json.dumps(catalog, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=state, prefix=".personas-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        ensure_private_file_permissions(tmp_name, 0o600)
        atomic_replace(tmp_name, personas_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    selected = merged_by_id.get(clean_form, BUILTIN_PRESET_MAP["knight"])
    return {
        "ok": True,
        "form_id": clean_form,
        "persona": selected,
        "personas_file": str(personas_path),
    }


_POLLUTED_LOCAL_SOURCES = frozenset({
    "cloud",
    "cloud_api",
    "cloud_mailbox",
    "edge_relay",
    "edge_mcp",
    "oauth_mcp",
    "muse",
    "federated",
    "remote",
    "paired",
    "spoke",
    "peer",
})

_ACTOR_SPEC_RE = re.compile(r"^[a-z][a-z0-9._-]{0,47}$")


def _is_polluted_local_agent(
    aid: str,
    item: dict[str, Any],
    *,
    local_node_id: str | None = None,
    row: Any = None,
) -> bool:
    """Return True if an agent entry MUST NEVER be advertised/accepted as a node's local_agent."""
    clean_aid = str(aid or "").strip().lower()
    if not clean_aid:
        return True
    if is_archived(item) or (isinstance(row, dict) and row.get("archived")):
        return True
    raw_role = str(item.get("role") or "agent").strip().lower()
    if raw_role != "agent":
        return True
    if (
        item.get("pairing_status")
        or ("lan_deadline" in item)
        or item.get("lan_revision")
        or item.get("bound_task")
        or item.get("external_task_only")
        or item.get("member_kind") in {"collaborator", "byoa_agent"}
    ):
        return True
    if clean_aid in CLOUD_ACTOR_IDS or is_cloud_member_hint(clean_aid, item, row=row):
        return True
    raw_origin = str(item.get("origin_type") or "").strip().lower()
    if raw_origin in {"cloud", "federated"}:
        return True
    raw_source = str(item.get("source") or "").strip().lower()
    if raw_source in _POLLUTED_LOCAL_SOURCES:
        return True
    if local_node_id:
        meta = derive_member_metadata(clean_aid, item, row=row, local_node_id=local_node_id)
        if meta["origin_type"] != "local" or meta["host_node_id"] != str(local_node_id).strip().lower():
            return True
    return False


def _sanitize_reported_local_agents(
    raw: Any,
    *,
    host_node_id: str | None = None,
) -> list[dict[str, Any]]:
    """Sanitize and purify reported `local_agents`, rejecting cloud/federated/archived pollution."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    eff_host = str(host_node_id or "").strip().lower()
    for item in raw[:32]:
        if isinstance(item, str):
            aid = item.strip().lower()[:48]
            if not aid or aid in seen or aid in CLOUD_ACTOR_IDS:
                continue
            seen.add(aid)
            meta = derive_member_metadata(aid, {"role": "agent"}, local_node_id=eff_host or None)
            out.append({
                "id": aid,
                "name": item.strip()[:80],
                "adapter": "",
                "online": True,
                "source": "local",
                "origin_type": "local",
                "connection_mode": meta["connection_mode"],
            })
        elif isinstance(item, dict):
            aid = str(item.get("id") or item.get("actor") or "").strip().lower()[:48]
            if not aid or aid in seen:
                continue
            if _is_polluted_local_agent(aid, item, local_node_id=eff_host or None):
                continue
            seen.add(aid)
            meta = derive_member_metadata(aid, item, local_node_id=eff_host or None)
            conn_mode = normalize_connection_mode(item.get("connection_mode")) or meta["connection_mode"]
            online_val = bool(item.get("online", item.get("recent", False)))
            out.append({
                "id": aid,
                "name": str(item.get("name") or item.get("display_name") or aid).strip()[:80],
                "adapter": str(item.get("adapter") or "").strip()[:32],
                "online": online_val,
                "source": "local",
                "origin_type": "local",
                "connection_mode": conn_mode,
            })
    return out


def _parse_iso_timestamp_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def collect_purified_local_agents_from_state(state_dir: str | Path, node_id: str) -> list[dict[str, Any]]:
    """Collect strictly local, non-archived, non-cloud, non-paired agents for outbound Spoke sync."""
    state = Path(state_dir)
    identities_path = state / "identities.json"
    if not identities_path.is_file() or identities_path.is_symlink():
        return []
    try:
        raw = json.loads(identities_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []

    clean_node = str(node_id or "").strip().lower() or resolve_local_node_id(state_dir=state)
    reg_rows: dict[str, dict[str, Any]] = {}
    online_actors: set[str] = set()
    db_path = state / "central.sqlite"
    if db_path.is_file() and not db_path.is_symlink():
        try:
            with closing(sqlite3.connect(db_path, isolation_level=None, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                configure_connection(conn, db_path, timeout_ms=5000, set_journal=False)
                try:
                    for r in conn.execute("SELECT * FROM avalon_members").fetchall():
                        reg_rows[str(r["id"]).strip().lower()] = dict(r)
                except sqlite3.OperationalError:
                    pass
                now_epoch = time.time()
                try:
                    for (target,) in conn.execute(
                        "SELECT DISTINCT target FROM tasks "
                        "WHERE status IN ('accepted', 'running') AND lease_end IS NOT NULL AND lease_end > ?",
                        (now_epoch,),
                    ):
                        if target:
                            online_actors.add(str(target).strip().lower())
                except sqlite3.OperationalError:
                    pass
                try:
                    for r in conn.execute("SELECT actor, last_seen_at FROM desktop_sessions").fetchall():
                        seen_ts = _parse_iso_timestamp_epoch(r["last_seen_at"])
                        if seen_ts is not None and (now_epoch - seen_ts) <= 120.0:
                            online_actors.add(str(r["actor"]).strip().lower())
                except sqlite3.OperationalError:
                    pass
        except sqlite3.Error:
            pass

    agents: list[dict[str, Any]] = []
    seen: set[str] = set()
    for aid_raw, info in sorted(raw.items()):
        if not isinstance(info, dict) or info.get("role") != "agent":
            continue
        aid = str(aid_raw or "").strip().lower()
        if not aid or aid in seen:
            continue
        reg_row = reg_rows.get(aid)
        if _is_polluted_local_agent(aid, info, local_node_id=clean_node, row=reg_row):
            continue
        meta = derive_member_metadata(aid, info, row=reg_row, local_node_id=clean_node)
        if meta["origin_type"] != "local" or meta["host_node_id"] != clean_node:
            continue
        seen.add(aid)
        if isinstance(info.get("online"), bool):
            is_online = info["online"]
        elif isinstance(info.get("recent"), bool):
            is_online = info["recent"]
        else:
            is_online = aid in online_actors
        name_val = str((reg_row.get("display_name") if reg_row else "") or info.get("name") or aid)
        adapter_val = str(info.get("adapter") or (reg_row.get("adapter") if reg_row else "") or "")
        agents.append({
            "id": aid,
            "name": name_val,
            "adapter": adapter_val,
            "online": is_online,
            "source": "local",
            "origin_type": "local",
            "host_node_id": clean_node,
            "connection_mode": meta["connection_mode"],
        })
    return agents


def _roster_presence_label(
    *,
    origin_type: str,
    role: str,
    connection_mode: str,
    online: bool,
    node_status: str = "online",
    grant_status: str = "",
) -> str:
    if grant_status == "revoked":
        return "已吊销"
    if grant_status == "expired":
        return "已过期"
    if origin_type == "cloud":
        if online:
            return "云端在线"
        return "云端就绪" if grant_status != "unconnected" else "云端离线"
    if origin_type == "federated":
        if node_status == "offline":
            return "节点离线"
        if node_status == "idle":
            return "远端空闲"
        return "跨机在线" if online else "远端离线"
    if role == "user":
        return "本机在线" if online else "离线"
    if online:
        labels = {
            "mcp_stdio": "本机在线 (MCP)",
            "mcp_http": "本机在线 (MCP HTTP)",
            "saber_sidecar": "本机在线 (Saber)",
            "worker_poll": "本机在线 (Worker)",
        }
        return labels.get(connection_mode, "本机在线")
    offline_labels = {
        "mcp_stdio": "待连 (MCP)",
        "saber_sidecar": "离线 (Saber)",
    }
    return offline_labels.get(connection_mode, "离线")


def build_roster(server: Any, actor: str) -> dict[str, Any]:
    """Build the single authoritative 3-group roster (`local_node`, `federated_nodes`, `cloud_agents`, `all_members`)."""
    from .node_federation import DEFAULT_TRUST_TIER, NodeFederationStore, build_local_hub_identity

    store = getattr(server, "store", None)
    if store is not None and hasattr(store, "check_access"):
        store.check_access(actor)
    if hasattr(server, "_maybe_reload_identities_if_stale"):
        server._maybe_reload_identities_if_stale()

    local_ident = build_local_hub_identity(server)
    local_node_id = local_ident.node_id

    raw_identities: dict[str, Any] = {}
    if hasattr(server, "identities") and isinstance(server.identities, dict):
        srv_lock = getattr(server, "lock", None)
        if srv_lock is not None:
            with srv_lock:
                raw_identities = {k: dict(v) for k, v in server.identities.items() if isinstance(v, dict)}
        else:
            raw_identities = {k: dict(v) for k, v in server.identities.items() if isinstance(v, dict)}

    actor_ident = raw_identities.get(actor) if isinstance(raw_identities.get(actor), dict) else {}
    is_restricted = bool(
        (store is not None and hasattr(store, "is_collaborator") and store.is_collaborator(actor))
        or actor_ident.get("member_kind") == "byoa_agent"
    )

    reg_map: dict[str, dict[str, Any]] = {}
    reg = getattr(server, "member_registry", None)
    if reg is not None:
        try:
            reg_map = reg.by_id(identities_map=raw_identities, local_node_id=local_node_id)
        except Exception:
            reg_map = {}

    if hasattr(server, "members") and callable(server.members):
        visible_members = list(server.members(actor) or [])
    else:
        visible_members = [
            {"id": k, **v}
            for k, v in raw_identities.items()
            if isinstance(v, dict) and not is_archived(v)
        ]

    local_members: list[dict[str, Any]] = []
    cloud_agents: list[dict[str, Any]] = []
    fed_buckets: dict[str, dict[str, Any]] = {}
    seen_canonical: set[str] = set()

    # 1. Populate federated nodes from NodeFederationStore first (authoritative remote peer metadata).
    if not is_restricted:
        fed_store = getattr(server, "node_federation", None)
        if fed_store is None and getattr(server, "state", None) is not None:
            db_file = Path(server.state) / "central.sqlite"
            if db_file.is_file():
                try:
                    fed_store = NodeFederationStore(db_file, state_dir=server.state)
                except Exception:
                    fed_store = None
        if fed_store is not None:
            for node in fed_store.list_nodes():
                if node.node_id == local_node_id or node.role == "hub" or node.revoked_at:
                    continue
                node_online = node.status == "online"
                transport = node.active_transport or "unknown"
                bucket_members: list[dict[str, Any]] = []
                seen_node_agents: set[str] = set()
                for ag in node.local_agents or []:
                    if not isinstance(ag, dict):
                        continue
                    aid = str(ag.get("id") or ag.get("actor") or "").strip().lower()
                    if not aid or aid in seen_node_agents:
                        continue
                    if _is_polluted_local_agent(aid, ag):
                        continue
                    seen_node_agents.add(aid)
                    meta = derive_member_metadata(aid, ag, local_node_id=node.node_id)
                    conn_mode = normalize_connection_mode(ag.get("connection_mode")) or meta["connection_mode"]
                    ag_online = bool(node_online and ag.get("online", False))
                    canon = f"{aid}@{node.node_id}"
                    seen_canonical.add(canon)
                    name_val = str(ag.get("name") or ag.get("display_name") or aid)
                    bucket_members.append({
                        "id": aid,
                        "name": name_val,
                        "display_name": name_val,
                        "role": "agent",
                        "origin_type": "federated",
                        "host_node_id": node.node_id,
                        "node_id": node.node_id,
                        "canonical_address": canon,
                        "connection_mode": conn_mode,
                        "adapter": str(ag.get("adapter") or ""),
                        "online": ag_online,
                        "presence_label": _roster_presence_label(
                            origin_type="federated",
                            role="agent",
                            connection_mode=conn_mode,
                            online=ag_online,
                            node_status=node.status,
                        ),
                        "node_display_name": node.display_name,
                        "transport": transport,
                        "trust_tier": node.trust_tier,
                    })
                fed_buckets[node.node_id] = {
                    "node_id": node.node_id,
                    "display_name": node.display_name,
                    "form_id": node.form_id,
                    "os_family": node.os_family,
                    "status": node.status,
                    "online": node_online,
                    "transport": transport,
                    "trust_tier": node.trust_tier,
                    "members": bucket_members,
                }

    # 2. Classify visible local/cloud/legacy-paired members cleanly into the 3 groups.
    for m in visible_members:
        if not isinstance(m, dict):
            continue
        aid = str(m.get("id") or "").strip().lower()
        if not aid:
            continue
        raw_ident = raw_identities.get(aid) if isinstance(raw_identities.get(aid), dict) else {}
        reg_row = reg_map.get(aid)
        if is_archived(m) or is_archived(raw_ident) or (reg_row and reg_row.get("archived")):
            continue
        merged = {**raw_ident, **m}
        meta = derive_member_metadata(aid, merged, row=reg_row, local_node_id=local_node_id)
        origin_type = meta["origin_type"]
        host_node_id = meta["host_node_id"]
        conn_mode = meta["connection_mode"]
        canon = meta["canonical_address"]
        if canon in seen_canonical:
            continue
        seen_canonical.add(canon)

        role = str(merged.get("role") or "agent").strip().lower()
        grant_status = str(m.get("grant_status") or m.get("pairing_status") or "")
        if role == "user":
            is_online = bool(aid == str(actor or "").strip().lower() or m.get("online", m.get("recent", False)))
        else:
            is_online = bool(m.get("online", m.get("recent", False)))
            if grant_status in {"revoked", "expired"}:
                is_online = False
        name_val = str(m.get("display_name") or m.get("name") or (reg_row.get("display_name") if reg_row else "") or aid)
        entry: dict[str, Any] = {
            "id": aid,
            "name": name_val,
            "display_name": name_val,
            "role": role,
            "origin_type": origin_type,
            "host_node_id": host_node_id,
            "node_id": host_node_id,
            "canonical_address": canon,
            "connection_mode": conn_mode,
            "online": is_online,
            "presence_label": _roster_presence_label(
                origin_type=origin_type,
                role=role,
                connection_mode=conn_mode,
                online=is_online,
                grant_status=grant_status,
            ),
            "adapter": str(m.get("adapter") or raw_ident.get("adapter") or (reg_row.get("adapter") if reg_row else "") or ""),
            "coordinator": bool(m.get("coordinator") or raw_ident.get("coordinator")),
            "location": str(m.get("location") or raw_ident.get("location") or ""),
        }
        if reg_row:
            entry["role_title"] = str(reg_row.get("role_title") or "")
            entry["visual_preset"] = str(reg_row.get("visual_preset") or "knight")

        if origin_type == "local":
            local_members.append(entry)
        elif origin_type == "cloud":
            cloud_agents.append(entry)
        else:
            bucket = fed_buckets.get(host_node_id)
            if bucket is None:
                bucket = {
                    "node_id": host_node_id,
                    "display_name": name_val,
                    "form_id": "traveler",
                    "os_family": "unknown",
                    "status": "online" if is_online else "offline",
                    "online": is_online,
                    "transport": "paired",
                    "trust_tier": DEFAULT_TRUST_TIER,
                    "members": [],
                }
                fed_buckets[host_node_id] = bucket
            bucket["members"].append(entry)

    federated_nodes = list(fed_buckets.values())
    all_members = [
        *local_members,
        *(m for fn in federated_nodes for m in fn["members"]),
        *cloud_agents,
    ]
    return {
        "ok": True,
        "local_node": {
            "node_id": local_ident.node_id,
            "display_name": local_ident.display_name,
            "form_id": local_ident.form_id,
            "os_family": local_ident.os_family,
            "online": True,
            "members": local_members,
        },
        "federated_nodes": federated_nodes,
        "cloud_agents": cloud_agents,
        "all_members": all_members,
    }


def _parse_roster_target_spec(target_spec: Any) -> tuple[str, str]:
    if not isinstance(target_spec, str) or not target_spec.strip():
        raise Fault(400, "目标成员地址不能为空")
    raw = target_spec.strip()
    if raw.startswith("@"):
        raw = raw[1:].strip()
    if not raw or any(ch.isspace() for ch in raw) or "/" in raw or "\\" in raw or ".." in raw:
        raise Fault(400, "目标成员地址格式无效，须为 actor 或 actor@node_id")
    if raw.count("@") > 1:
        raise Fault(400, "目标成员地址最多包含一个 @node_id 后缀")
    if "@" in raw:
        actor_part, _, node_part = raw.partition("@")
        actor_clean = actor_part.strip().lower()
        node_clean = node_part.strip().lower()
        if not actor_clean or not NODE_ID_RE.fullmatch(node_clean):
            raise Fault(400, f"目标成员地址格式无效：{target_spec!r}")
        if not _ACTOR_SPEC_RE.fullmatch(actor_clean):
            raise Fault(400, f"成员标识格式无效：{actor_part!r}")
        return actor_clean, node_clean
    actor_clean = raw.lower()
    if not _ACTOR_SPEC_RE.fullmatch(actor_clean):
        raise Fault(400, f"成员标识格式无效：{raw!r}")
    return actor_clean, ""


def _build_resolved_target(member: dict[str, Any], *, resolution_source: str) -> dict[str, Any]:
    return {
        "ok": True,
        "id": member["id"],
        "actor": member["id"],
        "name": member["name"],
        "role": member["role"],
        "origin_type": member["origin_type"],
        "host_node_id": member["host_node_id"],
        "node_id": member["host_node_id"],
        "canonical_address": member["canonical_address"],
        "connection_mode": member["connection_mode"],
        "online": bool(member.get("online", False)),
        "presence_label": member["presence_label"],
        "is_local": member["origin_type"] == "local",
        "resolution_source": resolution_source,
        "member": dict(member),
    }


def _sort_disambiguation_candidates(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order = {"local": 0, "federated": 1, "cloud": 2}
    return sorted(
        members,
        key=lambda m: (order.get(m.get("origin_type", ""), 9), str(m.get("host_node_id") or ""), str(m.get("id") or "")),
    )


def resolve_target_address(
    server: Any,
    actor: str,
    target_spec: str,
    *,
    thread_participants: Any = None,
) -> dict[str, Any]:
    """Deterministically resolve `actor@node_id` or bare `actor` against `build_roster(server, actor)`.

    - Explicit `actor@node_id`: exact node match (404 if absent).
    - Bare `actor`:
      1. Unique already-enrolled match in `thread_participants` (409 if 2+ same-name participants enrolled).
      2. Unique global match in roster.
      3. Unique global online match in roster.
      4. Multi-node ambiguity -> raises `DisambiguationFault` (HTTP 409) with `.candidates` list; never guesses.
    """
    target_actor, target_node = _parse_roster_target_spec(target_spec)
    roster = build_roster(server, actor)
    all_members: list[dict[str, Any]] = roster["all_members"]
    local_node_id = roster["local_node"]["node_id"]

    # Case 1: Explicit actor@node_id exact match.
    if target_node:
        for m in all_members:
            if m["id"].lower() == target_actor and m["host_node_id"].lower() == target_node:
                return _build_resolved_target(m, resolution_source="explicit")
        raise Fault(404, f"找不到目标成员：{target_actor}@{target_node}")

    global_matches = [m for m in all_members if m["id"].lower() == target_actor]
    by_host = {m["host_node_id"].lower(): m for m in global_matches}

    # Case 2: Bare actor — check thread_participants first.
    if thread_participants:
        matched_parts: list[dict[str, Any]] = []
        seen_part_canon: set[str] = set()
        for entry in thread_participants:
            p_actor = ""
            p_node = ""
            if isinstance(entry, dict):
                p_actor = str(entry.get("actor") or entry.get("id") or "").strip().lower()
                raw_canon = str(entry.get("canonical_address") or entry.get("canonical_id") or "").strip()
                if "@" in raw_canon:
                    ca, _, cn = raw_canon.lstrip("@").partition("@")
                    p_actor = p_actor or ca.strip().lower()
                    p_node = cn.strip().lower()
                for key in ("host_node_id", "node_id", "effective_node_id"):
                    val = str(entry.get(key) or "").strip().lower()
                    if val:
                        p_node = val
                        break
            elif isinstance(entry, str):
                cleaned = entry.strip().lstrip("@")
                if "@" in cleaned:
                    ca, _, cn = cleaned.partition("@")
                    p_actor = ca.strip().lower()
                    p_node = cn.strip().lower()
                else:
                    p_actor = cleaned.lower()
            if p_actor != target_actor:
                continue
            if p_node in {"", "local"}:
                if local_node_id in by_host:
                    p_node = local_node_id
                elif CLOUD_HOST_NODE_ID in by_host:
                    p_node = CLOUD_HOST_NODE_ID
                else:
                    p_node = local_node_id
            matched_member = by_host.get(p_node)
            if matched_member is not None and matched_member["canonical_address"] not in seen_part_canon:
                seen_part_canon.add(matched_member["canonical_address"])
                matched_parts.append(matched_member)
        if len(matched_parts) == 1:
            return _build_resolved_target(matched_parts[0], resolution_source="thread_participant")
        if len(matched_parts) > 1:
            ordered = _sort_disambiguation_candidates(matched_parts)
            cands = [m["canonical_address"] for m in ordered]
            raise DisambiguationFault(
                f"本帖存在多个同名成员 @{target_actor}，请使用规范地址消歧：{', '.join(cands)}",
                actor_id=target_actor,
                candidates=cands,
                candidate_members=ordered,
            )

    # Case 3: Bare actor — global roster matching.
    if not global_matches:
        raise Fault(404, f"找不到目标成员：{target_actor}")
    if len(global_matches) == 1:
        return _build_resolved_target(global_matches[0], resolution_source="global_unique")

    online_matches = [m for m in global_matches if m.get("online")]
    if len(online_matches) == 1:
        return _build_resolved_target(online_matches[0], resolution_source="global_unique_online")

    ambiguous = _sort_disambiguation_candidates(online_matches if len(online_matches) >= 2 else global_matches)
    cands = [m["canonical_address"] for m in ambiguous]
    raise DisambiguationFault(
        f"多台节点均存在同名成员 @{target_actor}，请改用规范地址消歧：{', '.join(cands)}",
        actor_id=target_actor,
        candidates=cands,
        candidate_members=ambiguous,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="cmd", required=True)
    sync = subs.add_parser("sync-local-persona", help="合并并写入零密钥 .relay/personas.json")
    sync.add_argument("--state", type=Path, default=Path(".relay"))
    sync.add_argument("--form", default="traveler")
    sync.add_argument("--bundle-catalog", type=Path, default=None)
    sync.add_argument("--persona-json", default="")
    sync.add_argument("--display-name", default="")
    sync.add_argument("--role-title", default="")
    sync.add_argument("--persona-prompt", default="")
    sync.add_argument("--visual-preset", default="")
    args = parser.parse_args(argv)
    if args.cmd == "sync-local-persona":
        res = merge_local_personas(
            args.state,
            form_id=args.form,
            bundle_catalog=args.bundle_catalog,
            persona_json=args.persona_json,
            display_name=args.display_name,
            role_title=args.role_title,
            persona_prompt=args.persona_prompt,
            visual_preset=args.visual_preset,
        )
        print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
