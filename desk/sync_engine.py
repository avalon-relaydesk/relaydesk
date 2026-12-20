"""Avalon Sync v1 — Pure-Python Local-First Incremental Sync Engine (HLC + OpLog + Outbox).

Zero third-party dependencies beyond Python stdlib + Avalon's existing E2EE federation
data plane (`desk/peer_transport.py`) and ntfs3-safe SQLite (`desk/sqlite_compat.py`):
- Standalone SQLite store at `<state_dir>/sync.sqlite` (`sync_local_clock`, `sync_op_log`,
  `sync_applied_ops`, `sync_entity_versions`, `sync_peer_cursors`, `sync_outbox_batches`,
  `sync_conflicts`, `sync_room_acl`).
- Fixed-width lexicographic Hybrid Logical Clock (`<13-digit ms>-<4-hex>-<node_id>`) with
  60s future clock-skew poisoning guard (`MAX_HLC_DRIFT_MS = 60_000`).
- Syncs high-value entities:
  1. Saber core/long-term memories (`saber_core` / `saber_memory`, strictly excluding `node_identity`);
  2. Threads / messages / shared rooms (`owner_thread` for `owner_self`; `shared_room` for
     `owner_self` and ACL-allowlisted `external_peer` with secondary `PRIVATE_MATERIAL` redaction).
- Strict trust-tier firewall: `external_peer` is hard-blocked from `owner_full` / `sync_owner_full`.
- `zlib`-compressed batches strictly <= 96 KiB transmitted via live `peer_transport.send_envelope()`
  (`sync_push` / `sync_pull` / `sync_ack`) so every retry obtains a fresh monotonic E2EE `tx_seq`.
"""
from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import sqlite3
import tempfile
import threading
import time
from typing import Any, Callable
import uuid
import zlib

from .fs_compat import ensure_private_dir
from .public_text import PRIVATE_MATERIAL
from .sqlite_compat import configure_connection
from .store import Fault, as_json, timestamp, uid


SYNC_PROTO_VERSION = 1
SYNC_DB_FILENAME = "sync.sqlite"
SYNC_EPOCH_V36_KEY = "sync_epoch_v36"
MAX_HLC_DRIFT_MS = 60_000  # 60s future drift guard against poisoned clocks
MAX_SYNC_BATCH_BYTES = 96 * 1024  # 96 KiB hard ceiling (well below 192 KiB blind relay cap)
MAX_DECOMPRESSED_BATCH_BYTES = 512 * 1024  # Zip-bomb guard on inbound zlib+base64 batches
MAX_OPS_PER_BATCH = 200  # Hard inbound op count ceiling per batch (NEW-P0-02 / NEW-P1-01)
MAX_REMOTE_SEQ_STEP = 100_000  # Anti-poisoning bound on single-batch remote seq jump
MAX_OP_LOG_ROWS = 50_000  # Per-database sync_op_log safety ceiling
MAX_OPEN_CONFLICTS = 500
MAX_OPEN_CONFLICTS_PER_PEER = 100
MAX_SYNC_DB_BYTES = 64 * 1024 * 1024  # 64 MiB hard SQLite ceiling
ZLIB_THRESHOLD_BYTES = 1024
DEFAULT_MAX_BATCH_OPS = 50
DEFAULT_BACKGROUND_SYNC_INTERVAL = 15.0
AUTO_PULL_DEBOUNCE_SECONDS = 5.0
OUTBOX_BACKOFF_SCHEDULE: tuple[float, ...] = (2.0, 4.0, 8.0, 30.0, 60.0)
POLICY_DENIED_BACKOFF_SCHEDULE: tuple[float, ...] = (60.0, 300.0, 900.0)
POLICY_DENIED_ERROR_CODES: frozenset[str] = frozenset({
    "policy_denied",
    "sync_owner_full_not_allowed",
    "external_peer_owner_full_denied",
    "sync_shared_room_not_allowed",
    "room_acl_denied",
    "room_acl_read_only",
    "room_acl_type_denied",
    "node_revoked",
    "node_not_trusted",
})
MAX_VAULT_CHUNK_BYTES = 131072  # 128 KiB hard ceiling per chunked Vault blob transfer
MAX_VAULT_FETCH_BYTES = 4 * 1024 * 1024  # 4 MiB ceiling matching desk.vault.MAX_VAULT_DOC_BYTES
MAX_LIGHT_SUMMARY_CHARS = 600
MAX_PROJECT_MEMORY_INDEX_BYTES = 8192
MAX_HANDOFF_META_BYTES = 16384
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PROJECT_MEMORY_FORBIDDEN_BODY_KEYS: frozenset[str] = frozenset({
    "content",
    "body",
    "raw_bytes",
    "file_bytes",
    "blob",
    "data_b64",
    "chunk_b64",
    "local_path",
    "mirror_path",
})
_HANDOFF_FORBIDDEN_BODY_KEYS: frozenset[str] = frozenset({
    "raw_bytes",
    "file_bytes",
    "blob",
    "data_b64",
    "chunk_b64",
    "local_path",
    "mirror_path",
})

HLC_RE = re.compile(r"^(\d{13})-([0-9A-Fa-f]{4})-([a-z0-9][a-z0-9._-]{0,47})$")

DOMAIN_SABER_CORE = "saber_core"
DOMAIN_SABER_MEMORY = "saber_memory"
DOMAIN_OWNER_THREAD = "owner_thread"
DOMAIN_SHARED_ROOM = "shared_room"

VALID_SYNC_DOMAINS = frozenset({
    DOMAIN_SABER_CORE,
    DOMAIN_SABER_MEMORY,
    DOMAIN_OWNER_THREAD,
    DOMAIN_SHARED_ROOM,
})
OWNER_ONLY_DOMAINS = frozenset({
    DOMAIN_SABER_CORE,
    DOMAIN_SABER_MEMORY,
    DOMAIN_OWNER_THREAD,
})
SHARED_ROOM_DOMAINS = frozenset({DOMAIN_SHARED_ROOM})

SCOPE_OWNER_FULL = "owner_full"
SCOPE_SHARED_ROOM = "shared_room"
VALID_SCOPES = frozenset({SCOPE_OWNER_FULL, SCOPE_SHARED_ROOM})

VALID_OP_KINDS = frozenset({"upsert", "insert", "patch", "tombstone", "supersede"})
EXCLUDED_CORE_BLOCKS = frozenset({"node_identity", "charter_notes"})

SABER_CORE_ENTITY_TYPES = frozenset({"core_block", "saber_core_block"})
SABER_MEMORY_ENTITY_TYPES = frozenset({"memory", "saber_memory"})
THREAD_ENTITY_TYPES = frozenset({"thread", "shared_thread"})
MESSAGE_ENTITY_TYPES = frozenset({"message", "shared_message"})
THREAD_PARTICIPANT_ENTITY_TYPES = frozenset({"thread_participant"})
PROJECT_MEMORY_INDEX_ENTITY_TYPES = frozenset({"project_memory_index"})
HANDOFF_META_ENTITY_TYPES = frozenset({"handoff_meta"})
ROUNDTABLE_ENTITY_TYPES = frozenset({"roundtable", "roundtable_turn", "rt_turn"})
THREAD_MESSAGE_ENTITY_TYPES = frozenset({
    "thread",
    "message",
    "shared_thread",
    "shared_message",
    "thread_participant",
    "project_memory_index",
    "handoff_meta",
    "roundtable",
    "roundtable_turn",
    "rt_turn",
})
SHARED_ROOM_ALLOWED_ENTITY_TYPES = frozenset({
    "roundtable",
    "roundtable_turn",
    "rt_turn",
    "peer_link",
    "peer_link_item",
    "handoff",
    "handoff_meta",
    "thread",
    "message",
    "shared_thread",
    "shared_message",
    "thread_participant",
    "project_memory_index",
})
APPEND_ONLY_ENTITY_TYPES = frozenset({"message", "shared_message", "roundtable_turn", "rt_turn"})
VALID_ROOM_TYPES = frozenset({"roundtable", "peer_link", "handoff", "thread"})

_SENSITIVE_EXTERNAL_KEYS = frozenset({
    "api_key",
    "access_token",
    "refresh_token",
    "app_secret",
    "private_key",
    "secret",
    "password",
    "passwd",
    "token",
    "cookie",
    "authorization",
    "credential",
    "withheld_json",
    "lease",
    "lease_end",
    "worker_owners",
})
_SENSITIVE_EXTERNAL_KEY_RE = re.compile(
    r"(?i)(?:password|passwd|secret|private_key|priv_key|token|credential|authorization|cookie|cipher|ed25519_priv|x25519_priv|api_key)"
)
_EXTRA_SECRET_RE = re.compile(
    r"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{16,}|tskey-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{8,})\b)"
)

SYNC_SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_local_clock (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    node_id TEXT NOT NULL,
    physical_ms INTEGER NOT NULL,
    logical INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_op_log (
    local_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id TEXT NOT NULL UNIQUE,
    hlc TEXT NOT NULL,
    origin_node_id TEXT NOT NULL,
    sync_domain TEXT NOT NULL CHECK (
        sync_domain IN ('saber_core', 'saber_memory', 'owner_thread', 'shared_room')
    ),
    room_id TEXT NOT NULL DEFAULT '',
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    op_kind TEXT NOT NULL CHECK (op_kind IN ('upsert', 'insert', 'patch', 'tombstone', 'supersede')),
    parent_hlc TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_op_domain_seq
    ON sync_op_log(sync_domain, local_seq);
CREATE INDEX IF NOT EXISTS idx_sync_op_room_seq
    ON sync_op_log(sync_domain, room_id, local_seq);
CREATE INDEX IF NOT EXISTS idx_sync_op_entity
    ON sync_op_log(entity_type, entity_id, hlc);
CREATE INDEX IF NOT EXISTS idx_sync_op_hlc
    ON sync_op_log(hlc);

CREATE TABLE IF NOT EXISTS sync_applied_ops (
    op_id TEXT PRIMARY KEY,
    origin_node_id TEXT NOT NULL,
    hlc TEXT NOT NULL,
    sync_domain TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_applied_hlc
    ON sync_applied_ops(sync_domain, hlc);

CREATE TABLE IF NOT EXISTS sync_entity_versions (
    sync_domain TEXT NOT NULL DEFAULT 'owner_thread',
    room_id TEXT NOT NULL DEFAULT '',
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    field_name TEXT NOT NULL DEFAULT '*',
    current_hlc TEXT NOT NULL,
    origin_node_id TEXT NOT NULL DEFAULT '',
    last_op_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_sha256 TEXT NOT NULL DEFAULT '',
    deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (sync_domain, room_id, entity_type, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_sync_entity_lookup
    ON sync_entity_versions(entity_type, entity_id);

CREATE TABLE IF NOT EXISTS sync_peer_cursors (
    peer_node_id TEXT NOT NULL,
    sync_domain TEXT NOT NULL,
    room_id TEXT NOT NULL DEFAULT '',
    last_pushed_local_seq INTEGER NOT NULL DEFAULT 0,
    last_pulled_remote_seq INTEGER NOT NULL DEFAULT 0,
    last_remote_head_seq INTEGER NOT NULL DEFAULT 0,
    last_remote_head_hlc TEXT NOT NULL DEFAULT '',
    pending_retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0.0,
    last_sync_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (peer_node_id, sync_domain, room_id)
);

CREATE TABLE IF NOT EXISTS sync_outbox_batches (
    batch_id TEXT PRIMARY KEY,
    peer_node_id TEXT NOT NULL,
    sync_domain TEXT NOT NULL,
    room_id TEXT NOT NULL DEFAULT '',
    from_local_seq INTEGER NOT NULL,
    to_local_seq INTEGER NOT NULL,
    op_count INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'in_flight', 'acked', 'failed_retry', 'dead_letter', 'cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0.0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_outbox_peer_status
    ON sync_outbox_batches(peer_node_id, status, next_retry_at);

CREATE TABLE IF NOT EXISTS sync_conflicts (
    conflict_id TEXT PRIMARY KEY,
    sync_domain TEXT NOT NULL,
    room_id TEXT NOT NULL DEFAULT '',
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    field_name TEXT NOT NULL DEFAULT '*',
    winner_op_id TEXT NOT NULL,
    winner_hlc TEXT NOT NULL,
    winner_node_id TEXT NOT NULL,
    winner_snapshot_json TEXT NOT NULL,
    loser_op_id TEXT NOT NULL,
    loser_hlc TEXT NOT NULL,
    loser_node_id TEXT NOT NULL,
    loser_snapshot_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (
        status IN (
            'open',
            'resolved_keep_local',
            'resolved_keep_remote',
            'resolved_keep_winner',
            'resolved_restore_loser',
            'resolved_merged',
            'dismissed'
        )
    ),
    created_at TEXT NOT NULL,
    resolved_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sync_conflicts_status
    ON sync_conflicts(status, created_at DESC);

CREATE TABLE IF NOT EXISTS sync_room_acl (
    peer_node_id TEXT NOT NULL,
    room_type TEXT NOT NULL DEFAULT 'roundtable' CHECK (room_type IN ('roundtable', 'peer_link', 'handoff', 'thread')),
    room_id TEXT NOT NULL,
    access_mode TEXT NOT NULL DEFAULT 'read_only' CHECK (access_mode IN ('read_only', 'read_write')),
    granted_by TEXT NOT NULL DEFAULT 'owner',
    granted_at TEXT NOT NULL,
    revoked_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (peer_node_id, room_type, room_id)
);
CREATE INDEX IF NOT EXISTS idx_sync_room_acl_active
    ON sync_room_acl(peer_node_id, revoked_at);

CREATE TABLE IF NOT EXISTS sync_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_policy_backoff (
    peer_node_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    denial_count INTEGER NOT NULL DEFAULT 0,
    backoff_seconds REAL NOT NULL DEFAULT 60.0,
    blocked_until REAL NOT NULL DEFAULT 0.0,
    tripped INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    last_denied_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (peer_node_id, scope)
);
"""


class SyncError(ValueError):
    """Base error for Avalon Sync v1."""


class ClockSkewError(SyncError):
    """Raised when an inbound HLC exceeds the 60s future clock-skew limit."""


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sanitize_node_id(raw: str | None) -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", str(raw or "").strip().lower()).strip(".-_")
    if not cleaned:
        host = re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().lower()).strip("-")[:20] or "local"
        cleaned = f"{host}-node"
    if not cleaned[0].isalnum():
        cleaned = f"n-{cleaned}"
    return cleaned[:48]


def format_hlc(physical_ms: int, logical: int, node_id: str) -> str:
    pt = max(0, int(physical_ms))
    lc = max(0, min(int(logical), 0xFFFF))
    nid = _sanitize_node_id(node_id)
    return f"{pt:013d}-{lc:04X}-{nid}"


def parse_hlc(hlc_str: str) -> tuple[int, int, str]:
    text = str(hlc_str or "").strip()
    m = HLC_RE.fullmatch(text)
    if not m:
        raise SyncError(f"invalid HLC format: {hlc_str!r}")
    return int(m.group(1)), int(m.group(2), 16), m.group(3)


def _redact_string_for_external(text: str) -> tuple[str, bool]:
    changed = False
    out = text
    if _EXTRA_SECRET_RE.search(out):
        out = _EXTRA_SECRET_RE.sub("[REDACTED]", out)
        changed = True
    if PRIVATE_MATERIAL.search(out):
        out = PRIVATE_MATERIAL.sub("[REDACTED]", out)
        changed = True
    return out, changed


def sanitize_payload_for_external(payload: Any) -> tuple[Any, bool]:
    """Secondary PRIVATE_MATERIAL redaction pass before transmitting shared-room ops to external_peer."""
    if isinstance(payload, str):
        return _redact_string_for_external(payload)
    if isinstance(payload, list):
        changed = False
        items: list[Any] = []
        for elem in payload:
            clean_elem, elem_changed = sanitize_payload_for_external(elem)
            changed = changed or elem_changed
            items.append(clean_elem)
        return items, changed
    if isinstance(payload, dict):
        changed = False
        cleaned: dict[str, Any] = {}
        for k, v in payload.items():
            key_str = str(k)
            key_low = key_str.strip().lower()
            if key_low in _SENSITIVE_EXTERNAL_KEYS or _SENSITIVE_EXTERNAL_KEY_RE.search(key_low):
                changed = True
                continue
            clean_v, v_changed = sanitize_payload_for_external(v)
            changed = changed or v_changed
            cleaned[key_str] = clean_v
        return cleaned, changed
    return payload, False


def _infer_room_type(entity_type: str, explicit_room_type: str | None = None) -> str | None:
    if explicit_room_type and str(explicit_room_type).strip().lower() in VALID_ROOM_TYPES:
        return str(explicit_room_type).strip().lower()
    et = str(entity_type or "").strip().lower()
    if et in ROUNDTABLE_ENTITY_TYPES:
        return "roundtable"
    if et in THREAD_ENTITY_TYPES or et in MESSAGE_ENTITY_TYPES or et in THREAD_PARTICIPANT_ENTITY_TYPES:
        return "thread"
    if et in {"peer_link", "peer_link_item"}:
        return "peer_link"
    if et in {"handoff", "handoff_meta", "project_memory_index"}:
        return "handoff"
    return None


def _scope_for_domain(sync_domain: str, room_id: str = "") -> str:
    dom = str(sync_domain or "").strip().lower()
    rid = str(room_id or "").strip()
    if dom in OWNER_ONLY_DOMAINS:
        return SCOPE_OWNER_FULL
    if dom == DOMAIN_SHARED_ROOM:
        return f"{SCOPE_SHARED_ROOM}:{rid}" if rid else SCOPE_SHARED_ROOM
    return SCOPE_OWNER_FULL


def _is_policy_denied_code(code: str | None) -> bool:
    clean = str(code or "").strip().lower()
    if not clean:
        return False
    if clean in POLICY_DENIED_ERROR_CODES:
        return True
    return any(tok in clean for tok in ("policy_denied", "not_allowed", "owner_full_denied", "room_acl_"))


def _ensure_project_memory_storage_state_col(conn: sqlite3.Connection) -> None:
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(project_memory)").fetchall()}
    if cols and "storage_state" not in cols:
        try:
            conn.execute("ALTER TABLE project_memory ADD COLUMN storage_state TEXT NOT NULL DEFAULT 'local'")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise


def _sanitize_vault_rel_path(raw: Any) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text or len(text) > 300:
        return ""
    if text.startswith(("/", "~")) or ":" in text or ".." in text or "\x00" in text:
        return ""
    parts = [p for p in text.split("/") if p]
    if len(parts) < 2 or parts[0] not in {"docs", "handoffs", "attachments"}:
        return ""
    if any(p in {".", ".."} for p in parts):
        return ""
    return "/".join(parts)


def _sanitize_project_memory_index_payload(payload: dict[str, Any], *, entity_id: str = "") -> dict[str, Any]:
    """Strip full file content/local paths and cap summary <= 600 chars so large bodies NEVER enter `sync_op_log`."""
    from .handoff_ledger import truncate_summary

    cleaned: dict[str, Any] = {}
    raw_summary = str(payload.get("summary") or "").strip()
    if not raw_summary:
        # Derive compact summary before unconditionally discarding any body/content key.
        raw_body = str(payload.get("content") or payload.get("body") or "").strip()
        raw_title = str(payload.get("title") or "").strip()
        if raw_body:
            raw_summary = f"{raw_title}：{raw_body}" if raw_title else raw_body
        else:
            raw_summary = raw_title
    cleaned["summary"] = truncate_summary(raw_summary, max_chars=MAX_LIGHT_SUMMARY_CHARS)
    cleaned["id"] = str(payload.get("id") or payload.get("doc_id") or entity_id or "").strip()[:128]
    cleaned["scope"] = str(payload.get("scope") or "").strip()[:128]
    cleaned["project"] = str(payload.get("project") or "").strip()[:80]
    cleaned["doc_key"] = str(payload.get("doc_key") or "").strip()[:160]
    raw_ver = payload.get("version", 1)
    try:
        cleaned["version"] = max(1, int(raw_ver)) if not isinstance(raw_ver, bool) else 1
    except (TypeError, ValueError):
        cleaned["version"] = 1
    cleaned["title"] = str(payload.get("title") or "").strip()[:240]
    cleaned["kind"] = str(payload.get("kind") or "doc").strip()[:48] or "doc"
    cleaned["author"] = str(payload.get("author") or "").strip()[:128]
    cleaned["ref"] = _sanitize_vault_rel_path(payload.get("ref")) or str(payload.get("ref") or "").strip()[:200]
    if cleaned["ref"] and (":" in cleaned["ref"] or cleaned["ref"].startswith("/") or "\\" in cleaned["ref"]):
        cleaned["ref"] = ""
    cleaned["file_path"] = _sanitize_vault_rel_path(payload.get("file_path"))
    cleaned["mime_type"] = str(payload.get("mime_type") or "text/markdown").strip()[:120] or "text/markdown"
    sha = str(payload.get("sha256") or "").strip().lower()
    cleaned["sha256"] = sha if _SHA256_HEX_RE.fullmatch(sha) else ""
    raw_size = payload.get("size_bytes", 0)
    try:
        cleaned["size_bytes"] = max(0, int(raw_size)) if not isinstance(raw_size, bool) else 0
    except (TypeError, ValueError):
        cleaned["size_bytes"] = 0
    cleaned["origin_node_id"] = str(payload.get("origin_node_id") or "").strip().lower()[:128]
    cleaned["thread_id"] = str(payload.get("thread_id") or "").strip()[:128]
    cleaned["source_handoff_id"] = str(payload.get("source_handoff_id") or "").strip()[:128] or None
    cleaned["superseded_by"] = str(payload.get("superseded_by") or "").strip()[:128]
    cleaned["parent_sha256"] = (
        str(payload.get("parent_sha256") or "").strip().lower()
        if _SHA256_HEX_RE.fullmatch(str(payload.get("parent_sha256") or "").strip().lower())
        else ""
    )
    cleaned["status"] = str(payload.get("status") or "active").strip()[:32] or "active"
    cleaned["created_at"] = str(payload.get("created_at") or "").strip()[:64]
    cleaned["updated_at"] = str(payload.get("updated_at") or "").strip()[:64]

    raw_tags = payload.get("tags")
    if isinstance(raw_tags, str):
        try:
            raw_tags = json.loads(raw_tags)
        except ValueError:
            raw_tags = []
    tags_out: list[str] = []
    if isinstance(raw_tags, list):
        for t in raw_tags[:24]:
            s = str(t or "").strip()[:64]
            if s and s not in tags_out:
                tags_out.append(s)
    cleaned["tags"] = tags_out

    # Ensure strictly NO forbidden body/path keys slipped through.
    for bad_key in _PROJECT_MEMORY_FORBIDDEN_BODY_KEYS:
        cleaned.pop(bad_key, None)

    encoded_len = len(_canonical_json(cleaned).encode("utf-8"))
    if encoded_len > MAX_PROJECT_MEMORY_INDEX_BYTES:
        raise Fault(413, f"project_memory_index 轻索引体积超过 {MAX_PROJECT_MEMORY_INDEX_BYTES} 字节上限")
    return cleaned


def _sanitize_handoff_meta_payload(payload: dict[str, Any], *, entity_id: str = "") -> dict[str, Any]:
    """Keep only bounded light metadata for `handoff_meta` ops (never full file bodies)."""
    cleaned: dict[str, Any] = {}
    for k, v in payload.items():
        ks = str(k)
        if ks.lower() in _HANDOFF_FORBIDDEN_BODY_KEYS:
            continue
        cleaned[ks] = v
    cleaned["id"] = str(cleaned.get("id") or cleaned.get("handoff_id") or entity_id or "").strip()[:128]
    cleaned["thread_id"] = str(cleaned.get("thread_id") or "").strip()[:128]
    cleaned["scope"] = str(cleaned.get("scope") or "").strip()[:128]
    cleaned["project"] = str(cleaned.get("project") or "").strip()[:80]
    cleaned["from_actor"] = str(cleaned.get("from_actor") or "").strip()[:128]
    cleaned["to_actor"] = str(cleaned.get("to_actor") or "").strip()[:128]
    cleaned["goal"] = str(cleaned.get("goal") or "").strip()[:1000]
    cleaned["status"] = str(cleaned.get("status") or "open").strip().lower()[:32] or "open"
    cleaned["storage_scope"] = str(cleaned.get("storage_scope") or "project").strip().lower()
    if cleaned["storage_scope"] not in {"task", "project"}:
        cleaned["storage_scope"] = "project"
    encoded_len = len(_canonical_json(cleaned).encode("utf-8"))
    if encoded_len > MAX_HANDOFF_META_BYTES:
        raise Fault(413, f"handoff_meta 轻索引体积超过 {MAX_HANDOFF_META_BYTES} 字节上限")
    return cleaned


def _build_conflict_branch_file_path(
    base_file_path: str,
    *,
    doc_key: str,
    version: int,
    sha256: str,
    kind: str = "doc",
    date_prefix: str = "",
) -> str:
    """Build deterministic dual-file coexistence path (`<subdir>/...-v<ver>-<h8>.md`) for concurrent doc_key edits."""
    from . import vault

    h8 = (sha256[:8] if _SHA256_HEX_RE.fullmatch(str(sha256 or "").lower()) else hashlib.sha256(f"{doc_key}:{version}".encode("utf-8")).hexdigest()[:8])
    eff_ver = max(1, int(version or 1))
    clean_base = _sanitize_vault_rel_path(base_file_path)
    if clean_base:
        pp = PurePosixPath(clean_base)
        subdir = pp.parts[0] if pp.parts and pp.parts[0] in {"docs", "handoffs", "attachments"} else vault._subdir_for_kind(kind)
        ext = pp.suffix.lower() if pp.suffix.lower() in vault.ALLOWED_VAULT_SUFFIXES else ".md"
        stem = pp.stem
        # Strip trailing `-vN` or `-vN-xxxxxxxx` so we never stack `-v2-v2-...`.
        stem = re.sub(r"-v\d+(?:-[0-9a-f]{8})?$", "", stem, flags=re.IGNORECASE)
        if not stem:
            stem = vault.safe_slug(doc_key or "doc", fallback="doc")
        filename = vault.validate_filename(f"{stem}-v{eff_ver}-{h8}{ext}")
        return f"{subdir}/{filename}"

    subdir = vault._subdir_for_kind(kind)
    safe_date = re.sub(r"[^0-9-]", "", str(date_prefix or "")[:10]) or timestamp()[:10]
    slug = vault.safe_slug(doc_key or "doc", fallback="doc")
    filename = vault.validate_filename(f"{safe_date}-{slug}-v{eff_ver}-{h8}.md")
    return f"{subdir}/{filename}"


def _is_placeholder_node_id(raw: str | None) -> bool:
    low = str(raw or "").strip().lower()
    return (not low) or low in {"node-.relay", "node-relay", "node-state"} or low.startswith("node-.")


def payload_contains_private_material(payload: Any) -> bool:
    try:
        serialized = _canonical_json(payload)
    except (TypeError, ValueError):
        serialized = str(payload)
    return bool(PRIVATE_MATERIAL.search(serialized) or _EXTRA_SECRET_RE.search(serialized))


def _resolve_sync_domain(entity_type: str, scope: str, room_id: str) -> str:
    et = str(entity_type or "").strip().lower()
    sc = str(scope or SCOPE_OWNER_FULL).strip().lower()
    if sc not in VALID_SCOPES:
        raise Fault(400, f"无效的同步范围 scope：{scope!r}（仅支持 owner_full 或 shared_room）")
    if et in SABER_CORE_ENTITY_TYPES:
        if sc != SCOPE_OWNER_FULL:
            raise Fault(403, "Saber 核心记忆仅允许 owner_full 同步，禁止共享给 external_peer")
        return DOMAIN_SABER_CORE
    if et in SABER_MEMORY_ENTITY_TYPES:
        if sc != SCOPE_OWNER_FULL:
            raise Fault(403, "Saber 长期记忆仅允许 owner_full 同步，禁止共享给 external_peer")
        return DOMAIN_SABER_MEMORY
    if et in {"roundtable", "roundtable_turn", "rt_turn"} or sc == SCOPE_SHARED_ROOM:
        if not str(room_id or "").strip():
            raise Fault(400, "shared_room 同步必须提供非空 room_id")
        return DOMAIN_SHARED_ROOM
    if et in THREAD_MESSAGE_ENTITY_TYPES:
        return DOMAIN_OWNER_THREAD
    # Allow explicit extensible entity types inside valid scopes
    if sc == SCOPE_SHARED_ROOM:
        if not str(room_id or "").strip():
            raise Fault(400, "shared_room 同步必须提供非空 room_id")
        return DOMAIN_SHARED_ROOM
    return DOMAIN_OWNER_THREAD


def pack_sync_push_envelope(
    *,
    batch_id: str,
    sync_domain: str,
    room_id: str,
    ops: list[dict[str, Any]],
    has_more: bool = False,
    in_reply_to: str = "",
    max_bytes: int = MAX_SYNC_BATCH_BYTES,
    force_zlib: bool = False,
) -> tuple[dict[str, Any], int]:
    """Pack a `sync_push` envelope strictly <= `max_bytes` (default 96 KiB) with automatic zlib compression.

    Returns `(envelope_dict, included_op_count)`.
    """
    cap = max(1024, min(int(max_bytes), MAX_SYNC_BATCH_BYTES))
    if not ops:
        env: dict[str, Any] = {
            "type": "sync_push",
            "sync_proto": SYNC_PROTO_VERSION,
            "batch_id": batch_id,
            "sync_domain": sync_domain,
            "room_id": room_id,
            "from_seq": 0,
            "to_seq": 0,
            "has_more": False,
            "encoding": "json",
            "ops": [],
        }
        if in_reply_to:
            env["in_reply_to"] = in_reply_to
        return env, 0

    ops_bounded = ops[:MAX_OPS_PER_BATCH]
    extra_truncated = len(ops) > len(ops_bounded)

    def _build_env(chunk: list[dict[str, Any]], more_flag: bool) -> tuple[dict[str, Any], int]:
        from_seq = int(chunk[0].get("local_seq") or 0)
        to_seq = int(chunk[-1].get("local_seq") or 0)
        raw_ops_bytes = _canonical_json(chunk).encode("utf-8")
        use_zlib = force_zlib or (len(raw_ops_bytes) > ZLIB_THRESHOLD_BYTES)
        env_obj: dict[str, Any] = {
            "type": "sync_push",
            "sync_proto": SYNC_PROTO_VERSION,
            "batch_id": batch_id,
            "sync_domain": sync_domain,
            "room_id": room_id,
            "from_seq": from_seq,
            "to_seq": to_seq,
            "has_more": bool(more_flag),
        }
        if in_reply_to:
            env_obj["in_reply_to"] = in_reply_to
        if use_zlib:
            compressed = zlib.compress(raw_ops_bytes, level=6)
            env_obj["encoding"] = "zlib+base64"
            env_obj["ops_blob"] = base64.b64encode(compressed).decode("ascii")
        else:
            env_obj["encoding"] = "json"
            env_obj["ops"] = chunk
        encoded_size = len(_canonical_json(env_obj).encode("utf-8"))
        return env_obj, encoded_size

    # Binary search / greedy fit to pack as many ops as possible within <= 96 KiB.
    selected_count = len(ops_bounded)
    built_env, built_size = _build_env(ops_bounded[:selected_count], has_more or extra_truncated)
    if built_size <= cap:
        return built_env, selected_count

    lo, hi = 1, len(ops_bounded)
    best_env: dict[str, Any] | None = None
    best_cnt = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        cand_env, cand_size = _build_env(ops_bounded[:mid], has_more or extra_truncated or (mid < len(ops_bounded)))
        if cand_size <= cap:
            best_env = cand_env
            best_cnt = mid
            lo = mid + 1
        else:
            hi = mid - 1

    if best_env is not None and best_cnt > 0:
        return best_env, best_cnt

    # Even 1 op uncompressed exceeded cap -> retry single op with forced zlib level 9.
    single_raw = _canonical_json(ops_bounded[:1]).encode("utf-8")
    compressed = zlib.compress(single_raw, level=9)
    single_env: dict[str, Any] = {
        "type": "sync_push",
        "sync_proto": SYNC_PROTO_VERSION,
        "batch_id": batch_id,
        "sync_domain": sync_domain,
        "room_id": room_id,
        "from_seq": int(ops_bounded[0].get("local_seq") or 0),
        "to_seq": int(ops_bounded[0].get("local_seq") or 0),
        "has_more": bool(has_more or len(ops) > 1),
        "encoding": "zlib+base64",
        "ops_blob": base64.b64encode(compressed).decode("ascii"),
    }
    if in_reply_to:
        single_env["in_reply_to"] = in_reply_to
    single_size = len(_canonical_json(single_env).encode("utf-8"))
    if single_size > cap:
        raise Fault(413, f"单条同步操作压缩后仍超过 {cap} 字节限制（{single_size} 字节）")
    return single_env, 1


def unpack_sync_push_ops(envelope: dict[str, Any], *, max_ops: int = MAX_OPS_PER_BATCH) -> list[dict[str, Any]]:
    """Decode `ops` from a `sync_push` envelope (supports bounded `json` and bounded `zlib+base64`)."""
    eff_max_ops = max(1, min(int(max_ops), MAX_OPS_PER_BATCH))
    encoding = str(envelope.get("encoding") or "json").strip().lower()
    if encoding == "json":
        raw_ops = envelope.get("ops")
        if not isinstance(raw_ops, list):
            raise SyncError("sync_push ops must be a list")
        if len(raw_ops) > eff_max_ops:
            raise SyncError(f"sync_push op count exceeds batch limit ({len(raw_ops)} > {eff_max_ops})")
        try:
            raw_bytes = _canonical_json(raw_ops).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise SyncError(f"invalid json sync_push ops: {exc}") from exc
        if len(raw_bytes) > MAX_DECOMPRESSED_BATCH_BYTES:
            raise SyncError("sync_push json payload exceeds safety limit")
        return [op for op in raw_ops if isinstance(op, dict)]
    if encoding == "zlib+base64":
        blob = envelope.get("ops_blob")
        if not isinstance(blob, str) or not blob.strip():
            raise SyncError("missing ops_blob for zlib+base64 sync_push")
        if len(blob.encode("ascii", errors="ignore")) > MAX_SYNC_BATCH_BYTES * 2:
            raise SyncError("sync_push ops_blob exceeds safety limit")
        try:
            compressed = base64.b64decode(blob.encode("ascii"), validate=True)
            decomp = zlib.decompressobj()
            raw_bytes = decomp.decompress(compressed, MAX_DECOMPRESSED_BATCH_BYTES + 1)
            if len(raw_bytes) > MAX_DECOMPRESSED_BATCH_BYTES or decomp.unconsumed_tail:
                raise SyncError("decompressed sync_push payload exceeds safety limit")
            raw_ops = json.loads(raw_bytes.decode("utf-8"))
        except SyncError:
            raise
        except Exception as exc:
            raise SyncError(f"failed to decode zlib+base64 sync_push: {exc}") from exc
        if not isinstance(raw_ops, list):
            raise SyncError("decoded sync_push ops must be a list")
        if len(raw_ops) > eff_max_ops:
            raise SyncError(f"sync_push op count exceeds batch limit ({len(raw_ops)} > {eff_max_ops})")
        return [op for op in raw_ops if isinstance(op, dict)]
    raise SyncError(f"unsupported sync_push encoding: {encoding!r}")


class HybridLogicalClock:
    """Monotonic persistent Hybrid Logical Clock with 60s future drift guard."""

    def __init__(
        self,
        node_id: str,
        *,
        wall_ms_fn: Callable[[], int] | None = None,
        max_drift_ms: int = MAX_HLC_DRIFT_MS,
    ) -> None:
        self.node_id = _sanitize_node_id(node_id)
        self._wall_ms_fn = wall_ms_fn or (lambda: int(time.time() * 1000))
        self.max_drift_ms = max(1000, int(max_drift_ms))
        self._lock = threading.Lock()
        self.physical_ms = 0
        self.logical = 0

    def load_state(self, physical_ms: int, logical: int) -> None:
        with self._lock:
            self.physical_ms = max(0, int(physical_ms))
            self.logical = max(0, min(int(logical), 0xFFFF))

    def current_hlc(self) -> str:
        with self._lock:
            pt = self.physical_ms if self.physical_ms > 0 else max(0, int(self._wall_ms_fn()))
            return format_hlc(pt, self.logical, self.node_id)

    def tick(self) -> tuple[str, int, int]:
        """Generate a strictly monotonic local HLC timestamp."""
        with self._lock:
            wall = max(0, int(self._wall_ms_fn()))
            if wall > self.physical_ms:
                self.physical_ms = wall
                self.logical = 0
            else:
                if self.logical >= 0xFFFF:
                    self.physical_ms += 1
                    self.logical = 0
                else:
                    self.logical += 1
            return format_hlc(self.physical_ms, self.logical, self.node_id), self.physical_ms, self.logical

    def receive(self, remote_hlc: str) -> tuple[str, int, int]:
        """Validate and merge a remote HLC while blocking >60s future clock poisoning."""
        remote_pt, remote_lc, _ = parse_hlc(remote_hlc)
        with self._lock:
            wall = max(0, int(self._wall_ms_fn()))
            if remote_pt > wall + self.max_drift_ms:
                drift_s = round((remote_pt - wall) / 1000.0, 2)
                raise ClockSkewError(
                    f"remote HLC exceeds max future drift ({drift_s}s > {self.max_drift_ms / 1000.0:.0f}s)"
                )
            max_pt = max(self.physical_ms, remote_pt, wall)
            if max_pt == self.physical_ms and max_pt == remote_pt:
                new_lc = max(self.logical, remote_lc) + 1
            elif max_pt == self.physical_ms:
                new_lc = self.logical + 1
            elif max_pt == remote_pt:
                new_lc = remote_lc + 1
            else:
                new_lc = 0
            if new_lc > 0xFFFF:
                max_pt += 1
                new_lc = 0
            self.physical_ms = max_pt
            self.logical = new_lc
            return format_hlc(self.physical_ms, self.logical, self.node_id), self.physical_ms, self.logical


class SyncEngine:
    """Avalon Sync v1 Local-First Incremental Sync Engine (R2 hardened + real business playback)."""

    def __init__(
        self,
        state_dir: Path | str,
        federation_store: Any = None,
        peer_transport: Any = None,
        *,
        local_node_id: str | None = None,
        event_bus: Any = None,
        store: Any = None,
        saber_apply_callback: Callable[[dict[str, Any]], Any] | None = None,
        wall_ms_fn: Callable[[], int] | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self._state_dir = self.state_dir
        self.db_path = self.state_dir / SYNC_DB_FILENAME
        self.federation_store = federation_store
        self.peer_transport = peer_transport
        srv = getattr(peer_transport, "server", None) if peer_transport is not None else None
        self.event_bus = (
            event_bus
            if event_bus is not None
            else (getattr(srv, "event_bus", None) or getattr(srv, "bus", None) if srv is not None else None)
        )
        self.store = store if store is not None else (getattr(srv, "store", None) if srv is not None else None)
        self.saber_apply_callback = saber_apply_callback
        self._lock = threading.RLock()
        self._bg_stop = threading.Event()
        self._bg_wake = threading.Event()
        self._bg_thread: threading.Thread | None = None
        self._bg_interval = DEFAULT_BACKGROUND_SYNC_INTERVAL
        self._pending_auto_pulls: dict[tuple[str, str, str], float] = {}
        self._last_auto_pull_at: dict[tuple[str, str, str], float] = {}
        self._legacy_waiters_lock = threading.Lock()
        self._legacy_waiters: dict[str, dict[str, Any]] = {}
        self._epoch_v36: dict[str, Any] = {}
        self._local_node_id = self._detect_local_node_id(local_node_id)
        self.clock = HybridLogicalClock(self._local_node_id, wall_ms_fn=wall_ms_fn)
        ensure_private_dir(self.state_dir, parents=True, exist_ok=True)
        self._init_db()

    def _detect_local_node_id(self, explicit: str | None) -> str:
        if explicit and str(explicit).strip() and not _is_placeholder_node_id(explicit):
            return _sanitize_node_id(explicit)
        if self.peer_transport is not None:
            srv = getattr(self.peer_transport, "server", None)
            if srv is not None:
                srv_node = getattr(srv, "node_id", None)
                if srv_node and not _is_placeholder_node_id(str(srv_node)):
                    return _sanitize_node_id(str(srv_node))
                try:
                    from . import node_federation

                    ident = node_federation.build_local_hub_identity(srv)
                    if ident and getattr(ident, "node_id", None) and not _is_placeholder_node_id(ident.node_id):
                        return _sanitize_node_id(ident.node_id)
                except Exception:
                    pass
        env_id = os.environ.get("AVALON_NODE_ID", "").strip()
        if env_id and not _is_placeholder_node_id(env_id):
            return _sanitize_node_id(env_id)
        if self.federation_store is not None:
            direct_id = getattr(self.federation_store, "local_node_id", None)
            if direct_id and not _is_placeholder_node_id(str(direct_id)):
                return _sanitize_node_id(str(direct_id))
            try:
                for node in self.federation_store.list_nodes():
                    if getattr(node, "role", "") == "hub" and getattr(node, "node_id", ""):
                        if not _is_placeholder_node_id(node.node_id):
                            return _sanitize_node_id(node.node_id)
            except Exception:
                pass
        hub_link = self.state_dir / "hub-link.json"
        if hub_link.is_file() and not hub_link.is_symlink():
            try:
                cfg = json.loads(hub_link.read_text(encoding="utf-8-sig"))
                if isinstance(cfg, dict) and cfg.get("node_id") and not _is_placeholder_node_id(str(cfg["node_id"])):
                    return _sanitize_node_id(str(cfg["node_id"]))
            except (OSError, ValueError):
                pass
        try:
            from . import node_federation

            form_id = str(os.environ.get("AVALON_SABER_FORM", "knight") or "knight").strip().lower() or "knight"
            return _sanitize_node_id(node_federation.default_local_node_id(form_id))
        except Exception:
            host = re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().lower()).strip("-")[:20] or "local"
            return _sanitize_node_id(f"{host}-knight")

    @property
    def local_node_id(self) -> str:
        return self._local_node_id

    def _connect(self, *, set_journal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        configure_connection(conn, self.db_path, timeout_ms=10000, set_journal=set_journal)
        return conn

    def _migrate_entity_versions_pk_locked(self, conn: sqlite3.Connection) -> None:
        cols = conn.execute("PRAGMA table_info(sync_entity_versions)").fetchall()
        if not cols:
            return
        pk_cols = [str(c["name"]) for c in sorted((c for c in cols if int(c["pk"] or 0) > 0), key=lambda c: int(c["pk"]))]
        if pk_cols == ["sync_domain", "room_id", "entity_type", "entity_id"]:
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DROP TABLE IF EXISTS sync_entity_versions_v2")
            conn.execute(
                """
                CREATE TABLE sync_entity_versions_v2 (
                    sync_domain TEXT NOT NULL DEFAULT 'owner_thread',
                    room_id TEXT NOT NULL DEFAULT '',
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    field_name TEXT NOT NULL DEFAULT '*',
                    current_hlc TEXT NOT NULL,
                    origin_node_id TEXT NOT NULL DEFAULT '',
                    last_op_id TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    payload_sha256 TEXT NOT NULL DEFAULT '',
                    deleted INTEGER NOT NULL DEFAULT 0,
                    deleted_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (sync_domain, room_id, entity_type, entity_id)
                )
                """
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO sync_entity_versions_v2(
                    sync_domain, room_id, entity_type, entity_id, field_name,
                    current_hlc, origin_node_id, last_op_id, payload_json, payload_sha256,
                    deleted, deleted_at, updated_at
                )
                SELECT
                    COALESCE(NULLIF(sync_domain, ''), 'owner_thread'),
                    CASE WHEN sync_domain='shared_room' THEN COALESCE(room_id, '') ELSE '' END,
                    entity_type, entity_id, COALESCE(NULLIF(field_name, ''), '*'),
                    current_hlc, origin_node_id, last_op_id, payload_json, payload_sha256,
                    deleted, deleted_at, updated_at
                FROM sync_entity_versions
                ORDER BY current_hlc ASC
                """
            )
            conn.execute("DROP TABLE sync_entity_versions")
            conn.execute("ALTER TABLE sync_entity_versions_v2 RENAME TO sync_entity_versions")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sync_entity_lookup ON sync_entity_versions(entity_type, entity_id)"
            )

    def _migrate_op_log_check_locked(self, conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='sync_op_log'"
        ).fetchone()
        if row is None:
            return
        ddl = str(row["sql"] or "")
        if "'supersede'" in ddl:
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DROP TABLE IF EXISTS sync_op_log_v2")
            conn.execute(
                """
                CREATE TABLE sync_op_log_v2 (
                    local_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    op_id TEXT NOT NULL UNIQUE,
                    hlc TEXT NOT NULL,
                    origin_node_id TEXT NOT NULL,
                    sync_domain TEXT NOT NULL CHECK (
                        sync_domain IN ('saber_core', 'saber_memory', 'owner_thread', 'shared_room')
                    ),
                    room_id TEXT NOT NULL DEFAULT '',
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    op_kind TEXT NOT NULL CHECK (op_kind IN ('upsert', 'insert', 'patch', 'tombstone', 'supersede')),
                    parent_hlc TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO sync_op_log_v2(
                    local_seq, op_id, hlc, origin_node_id, sync_domain, room_id,
                    entity_type, entity_id, op_kind, parent_hlc, payload_json, payload_sha256, created_at
                )
                SELECT
                    local_seq, op_id, hlc, origin_node_id, sync_domain, room_id,
                    entity_type, entity_id, op_kind, parent_hlc, payload_json, payload_sha256, created_at
                FROM sync_op_log
                ORDER BY local_seq ASC
                """
            )
            conn.execute("DROP TABLE sync_op_log")
            conn.execute("ALTER TABLE sync_op_log_v2 RENAME TO sync_op_log")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_op_domain_seq ON sync_op_log(sync_domain, local_seq)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_op_room_seq ON sync_op_log(sync_domain, room_id, local_seq)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_op_entity ON sync_op_log(entity_type, entity_id, hlc)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_op_hlc ON sync_op_log(hlc)")

    def _migrate_peer_cursors_locked(self, conn: sqlite3.Connection) -> None:
        cols = {str(c["name"]) for c in conn.execute("PRAGMA table_info(sync_peer_cursors)").fetchall()}
        if "last_remote_head_seq" not in cols:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("ALTER TABLE sync_peer_cursors ADD COLUMN last_remote_head_seq INTEGER NOT NULL DEFAULT 0")

    def _init_db(self) -> None:
        with closing(self._connect(set_journal=True)) as conn:
            conn.executescript(SYNC_SCHEMA)
            self._migrate_entity_versions_pk_locked(conn)
            self._migrate_op_log_check_locked(conn)
            self._migrate_peer_cursors_locked(conn)
            row = conn.execute(
                "SELECT node_id, physical_ms, logical FROM sync_local_clock WHERE singleton=1"
            ).fetchone()
            if row is not None:
                self.clock.load_state(int(row["physical_ms"]), int(row["logical"]))
                stored_nid = str(row["node_id"] or "")
                if _is_placeholder_node_id(stored_nid) and not _is_placeholder_node_id(self._local_node_id):
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute(
                            "UPDATE sync_local_clock SET node_id=?, updated_at=? WHERE singleton=1",
                            (self._local_node_id, timestamp()),
                        )
            else:
                _, pt, lc = self.clock.tick()
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO sync_local_clock(singleton, node_id, physical_ms, logical, updated_at)
                        VALUES (1, ?, ?, ?, ?)
                        """,
                        (self._local_node_id, pt, lc, timestamp()),
                    )
            self._epoch_v36 = self._ensure_sync_epoch_v36_locked(conn)

    def _snapshot_legacy_store_counts(self) -> dict[str, int]:
        counts = {"threads": 0, "messages": 0, "project_memory": 0}
        store = self._resolve_store()
        if store is None or not hasattr(store, "_connect"):
            return counts
        try:
            with closing(store._connect()) as sconn:
                for tbl in ("threads", "messages", "project_memory"):
                    exists = sconn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (tbl,),
                    ).fetchone()
                    if exists is not None:
                        row = sconn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                        counts[tbl] = int(row[0] or 0) if row else 0
        except Exception:
            pass
        return counts

    def _ensure_sync_epoch_v36_locked(self, conn: sqlite3.Connection, *, reset: bool = False) -> dict[str, Any]:
        """Establish the v3.6 incremental sync watermark once without ever backfilling historical DBs."""
        if not reset:
            row = conn.execute(
                "SELECT value FROM sync_meta WHERE key=?",
                (SYNC_EPOCH_V36_KEY,),
            ).fetchone()
            if row is not None and row["value"]:
                try:
                    loaded = json.loads(row["value"])
                    if isinstance(loaded, dict):
                        loaded.setdefault("epoch", "v3.6")
                        loaded.setdefault("epoch_op_seq", 0)
                        return loaded
                except ValueError:
                    pass
        seq_row = conn.execute("SELECT COALESCE(MAX(local_seq), 0) AS mx FROM sync_op_log").fetchone()
        epoch_op_seq = int(seq_row["mx"] or 0) if seq_row is not None else 0
        legacy_counts = self._snapshot_legacy_store_counts()
        now_iso = timestamp()
        epoch_obj: dict[str, Any] = {
            "epoch": "v3.6",
            "established_at": now_iso,
            "epoch_hlc": self.clock.current_hlc(),
            "epoch_op_seq": epoch_op_seq,
            "legacy_threads_count": legacy_counts["threads"],
            "legacy_messages_count": legacy_counts["messages"],
            "legacy_project_memory_count": legacy_counts["project_memory"],
            "backfill_disabled": True,
        }
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if reset:
                conn.execute(
                    """
                    INSERT INTO sync_meta(key, value, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (SYNC_EPOCH_V36_KEY, _canonical_json(epoch_obj), now_iso),
                )
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO sync_meta(key, value, updated_at) VALUES (?, ?, ?)",
                    (SYNC_EPOCH_V36_KEY, _canonical_json(epoch_obj), now_iso),
                )
        row_final = conn.execute("SELECT value FROM sync_meta WHERE key=?", (SYNC_EPOCH_V36_KEY,)).fetchone()
        if row_final is not None and row_final["value"]:
            try:
                parsed = json.loads(row_final["value"])
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
        return epoch_obj

    def get_sync_epoch_v36(self) -> dict[str, Any]:
        """Return the active `sync_epoch_v36` incremental watermark metadata."""
        with self._lock, closing(self._connect()) as conn:
            self._epoch_v36 = self._ensure_sync_epoch_v36_locked(conn, reset=False)
            return dict(self._epoch_v36)

    def establish_sync_epoch_v36(self, *, reset: bool = False) -> dict[str, Any]:
        """Explicitly ensure (or re-baseline when `reset=True`) the `sync_epoch_v36` watermark."""
        with self._lock, closing(self._connect()) as conn:
            self._epoch_v36 = self._ensure_sync_epoch_v36_locked(conn, reset=reset)
            return dict(self._epoch_v36)

    @property
    def epoch_op_seq(self) -> int:
        return int(self._epoch_v36.get("epoch_op_seq") or 0)

    def _persist_clock_locked(self, conn: sqlite3.Connection, physical_ms: int, logical: int) -> None:
        conn.execute(
            """
            INSERT INTO sync_local_clock(singleton, node_id, physical_ms, logical, updated_at)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(singleton) DO UPDATE SET
                node_id=excluded.node_id,
                physical_ms=CASE WHEN excluded.physical_ms > sync_local_clock.physical_ms
                    THEN excluded.physical_ms ELSE sync_local_clock.physical_ms END,
                logical=CASE WHEN excluded.physical_ms > sync_local_clock.physical_ms
                    THEN excluded.logical
                    WHEN excluded.physical_ms = sync_local_clock.physical_ms AND excluded.logical > sync_local_clock.logical
                    THEN excluded.logical
                    ELSE sync_local_clock.logical END,
                updated_at=excluded.updated_at
            """,
            (self._local_node_id, int(physical_ms), int(logical), timestamp()),
        )

    def _publish_event(self, event_type: str, data: dict[str, Any]) -> None:
        bus = self.event_bus
        if bus is None and self.peer_transport is not None:
            srv = getattr(self.peer_transport, "server", None)
            bus = getattr(srv, "event_bus", None) or getattr(srv, "bus", None) if srv is not None else None
        if bus is not None and hasattr(bus, "publish"):
            try:
                bus.publish(event_type, data, owner_only=True)
            except Exception:
                pass

    def _resolve_store(self) -> Any:
        if self.store is not None:
            return self.store
        if self.peer_transport is not None:
            srv = getattr(self.peer_transport, "server", None)
            if srv is not None:
                return getattr(srv, "store", None)
        return None

    # ------------------------------------------------------------------
    # Room ACL Management (`sync_room_acl`) & Trust-Change Circuit Cut
    # ------------------------------------------------------------------

    def grant_room_acl(
        self,
        peer_node_id: str,
        room_id: str,
        *,
        room_type: str = "roundtable",
        access_mode: str = "read_write",
        granted_by: str = "owner",
    ) -> dict[str, Any]:
        peer = str(peer_node_id or "").strip().lower()
        room = str(room_id or "").strip()
        rtype = str(room_type or "roundtable").strip().lower()
        mode = str(access_mode or "read_only").strip().lower()
        if not peer or not room:
            raise Fault(400, "peer_node_id 与 room_id 均不能为空")
        if rtype not in VALID_ROOM_TYPES:
            raise Fault(400, f"无效的 room_type：{room_type!r}")
        if mode not in {"read_only", "read_write"}:
            raise Fault(400, f"无效的 access_mode：{access_mode!r}")
        now_iso = timestamp()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO sync_room_acl(peer_node_id, room_type, room_id, access_mode, granted_by, granted_at, revoked_at)
                VALUES (?, ?, ?, ?, ?, ?, '')
                ON CONFLICT(peer_node_id, room_type, room_id) DO UPDATE SET
                    access_mode=excluded.access_mode,
                    granted_by=excluded.granted_by,
                    granted_at=excluded.granted_at,
                    revoked_at=''
                """,
                (peer, rtype, room, mode, str(granted_by or "owner")[:64], now_iso),
            )
            # Permission change resets policy-denial backoff/circuit breaker for this shared room.
            conn.execute(
                "DELETE FROM sync_policy_backoff WHERE peer_node_id=? AND scope IN (?, ?)",
                (peer, f"{SCOPE_SHARED_ROOM}:{room}", SCOPE_SHARED_ROOM),
            )
        return {
            "ok": True,
            "peer_node_id": peer,
            "room_type": rtype,
            "room_id": room,
            "access_mode": mode,
            "granted_at": now_iso,
        }

    def revoke_room_acl(
        self,
        peer_node_id: str,
        room_id: str | None = None,
        *,
        room_type: str | None = None,
    ) -> int:
        peer = str(peer_node_id or "").strip().lower()
        now_iso = timestamp()
        clauses = ["peer_node_id=?", "revoked_at=''"]
        params: list[Any] = [now_iso, peer]
        if room_id:
            clauses.append("room_id=?")
            params.append(str(room_id).strip())
        if room_type:
            clauses.append("room_type=?")
            params.append(str(room_type).strip().lower())
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"UPDATE sync_room_acl SET revoked_at=? WHERE {' AND '.join(clauses)}",
                params,
            )
            return int(cur.rowcount or 0)

    def list_room_acl(self, peer_node_id: str | None = None, *, active_only: bool = True) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            clauses: list[str] = []
            params: list[Any] = []
            if peer_node_id:
                clauses.append("peer_node_id=?")
                params.append(str(peer_node_id).strip().lower())
            if active_only:
                clauses.append("revoked_at=''")
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM sync_room_acl {where} ORDER BY peer_node_id, room_type, room_id",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def list_room_acls(self, peer_node_id: str | None = None, *, active_only: bool = True) -> list[dict[str, Any]]:
        """Frozen R2 alias for `list_room_acl` consumed by `/api/nodes/sync/acl`."""
        return self.list_room_acl(peer_node_id=peer_node_id, active_only=active_only)

    def _get_active_room_acl(
        self,
        conn: sqlite3.Connection,
        peer_node_id: str,
        room_id: str,
        *,
        room_type: str | None = None,
    ) -> str | None:
        peer = str(peer_node_id).strip().lower()
        room = str(room_id).strip()
        clean_rtype = str(room_type or "").strip().lower() if room_type else ""
        if clean_rtype:
            if clean_rtype not in VALID_ROOM_TYPES:
                return None
            row = conn.execute(
                """
                SELECT access_mode FROM sync_room_acl
                WHERE peer_node_id=? AND room_type=? AND room_id=? AND revoked_at=''
                """,
                (peer, clean_rtype, room),
            ).fetchone()
            return str(row["access_mode"]) if row is not None else None
        rows = conn.execute(
            """
            SELECT room_type, access_mode FROM sync_room_acl
            WHERE peer_node_id=? AND room_id=? AND revoked_at=''
            """,
            (peer, room),
        ).fetchall()
        if not rows:
            return None
        # When room_type is unspecified (envelope-level check), never escalate across distinct room_types:
        # require every active room_type row to agree or grant read_only unless all rows allow read_write.
        modes = {str(r["access_mode"]) for r in rows}
        if len(rows) == 1:
            return next(iter(modes))
        return "read_write" if modes == {"read_write"} else "read_only"

    def check_room_acl_access(
        self,
        peer_node_id: str,
        room_id: str,
        *,
        require_write: bool = False,
        room_type: str | None = None,
    ) -> tuple[bool, str]:
        """Public helper verifying whether `peer_node_id` holds an active ACL on `room_id`."""
        with closing(self._connect()) as conn:
            mode = self._get_active_room_acl(conn, peer_node_id, room_id, room_type=room_type)
        if mode is None:
            return False, "room_acl_denied"
        if require_write and mode != "read_write":
            return False, "room_acl_read_only"
        return True, ""

    # ------------------------------------------------------------------
    # Policy-Denial Exponential Backoff & Circuit Breaker (Cures 391 Storm)
    # ------------------------------------------------------------------

    def record_policy_denial(
        self,
        peer_node_id: str,
        scope: str,
        error_code: str = "policy_denied",
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record a policy denial for `(peer_node_id, scope)` with 60s -> 300s -> 900s backoff and circuit breaker."""
        peer = str(peer_node_id or "").strip().lower()
        clean_scope = str(scope or SCOPE_OWNER_FULL).strip().lower()
        clean_err = str(error_code or "policy_denied").strip()[:128]
        ts = time.time() if now is None else float(now)
        now_iso = timestamp(ts)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT denial_count FROM sync_policy_backoff WHERE peer_node_id=? AND scope=?",
                (peer, clean_scope),
            ).fetchone()
            denial_count = (int(row["denial_count"] or 0) + 1) if row is not None else 1
            sched_idx = min(denial_count - 1, len(POLICY_DENIED_BACKOFF_SCHEDULE) - 1)
            backoff_seconds = float(POLICY_DENIED_BACKOFF_SCHEDULE[sched_idx])
            blocked_until = ts + backoff_seconds
            tripped = 1 if denial_count >= len(POLICY_DENIED_BACKOFF_SCHEDULE) else 0
            conn.execute(
                """
                INSERT INTO sync_policy_backoff(
                    peer_node_id, scope, denial_count, backoff_seconds,
                    blocked_until, tripped, last_error, last_denied_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(peer_node_id, scope) DO UPDATE SET
                    denial_count=excluded.denial_count,
                    backoff_seconds=excluded.backoff_seconds,
                    blocked_until=excluded.blocked_until,
                    tripped=excluded.tripped,
                    last_error=excluded.last_error,
                    last_denied_at=excluded.last_denied_at,
                    updated_at=excluded.updated_at
                """,
                (peer, clean_scope, denial_count, backoff_seconds, blocked_until, tripped, clean_err, now_iso, now_iso),
            )
            # Drop any queued auto-pulls for this blocked (peer, scope) immediately.
            to_drop = [
                pk
                for pk in list(self._pending_auto_pulls.keys())
                if pk[0] == peer and _scope_for_domain(pk[1], pk[2]) == clean_scope
            ]
            for pk in to_drop:
                self._pending_auto_pulls.pop(pk, None)

        state_info = {
            "peer_node_id": peer,
            "scope": clean_scope,
            "denial_count": denial_count,
            "backoff_seconds": backoff_seconds,
            "blocked_until": blocked_until,
            "tripped": bool(tripped),
            "circuit_open": bool(tripped),
            "last_error": clean_err,
            "last_denied_at": now_iso,
        }
        self._publish_event("sync.policy_backoff", state_info)
        return state_info

    def is_policy_blocked(
        self,
        peer_node_id: str,
        scope: str,
        *,
        now: float | None = None,
    ) -> bool:
        """Return True if `(peer_node_id, scope)` is currently in policy-denial backoff or circuit-tripped."""
        peer = str(peer_node_id or "").strip().lower()
        clean_scope = str(scope or SCOPE_OWNER_FULL).strip().lower()
        if not peer or not clean_scope:
            return False
        ts = time.time() if now is None else float(now)
        scopes_to_check = [clean_scope]
        if clean_scope.startswith(f"{SCOPE_SHARED_ROOM}:"):
            scopes_to_check.append(SCOPE_SHARED_ROOM)
        placeholders = ",".join("?" for _ in scopes_to_check)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT blocked_until, tripped FROM sync_policy_backoff
                WHERE peer_node_id=? AND scope IN ({placeholders})
                """,
                [peer, *scopes_to_check],
            ).fetchall()
        for r in rows:
            if int(r["tripped"] or 0) != 0:
                return True
            if float(r["blocked_until"] or 0.0) > ts:
                return True
        return False

    def get_policy_backoff(
        self,
        peer_node_id: str | None = None,
        scope: str | None = None,
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]] | dict[str, Any] | None:
        """Inspect policy-denial backoff/circuit-breaker records."""
        ts = time.time() if now is None else float(now)
        clauses: list[str] = []
        params: list[Any] = []
        if peer_node_id:
            clauses.append("peer_node_id=?")
            params.append(str(peer_node_id).strip().lower())
        if scope:
            clauses.append("scope=?")
            params.append(str(scope).strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM sync_policy_backoff {where} ORDER BY peer_node_id, scope",
                params,
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            until = float(r["blocked_until"] or 0.0)
            tripped = bool(int(r["tripped"] or 0))
            items.append({
                "peer_node_id": r["peer_node_id"],
                "scope": r["scope"],
                "denial_count": int(r["denial_count"] or 0),
                "backoff_seconds": float(r["backoff_seconds"] or 0.0),
                "blocked_until": until,
                "remaining_seconds": round(max(0.0, until - ts), 2),
                "tripped": tripped,
                "circuit_open": tripped,
                "blocked": tripped or (until > ts),
                "last_error": str(r["last_error"] or ""),
                "last_denied_at": str(r["last_denied_at"] or ""),
            })
        if peer_node_id and scope:
            return items[0] if items else None
        return items

    def reset_policy_backoff(
        self,
        peer_node_id: str | None = None,
        scope: str | None = None,
    ) -> int:
        """Reset policy-denial backoff & circuit breaker (called on trust/ACL change or manual trigger)."""
        clauses: list[str] = []
        params: list[Any] = []
        if peer_node_id:
            clauses.append("peer_node_id=?")
            params.append(str(peer_node_id).strip().lower())
        if scope:
            clean_sc = str(scope).strip().lower()
            if clean_sc == SCOPE_SHARED_ROOM:
                clauses.append("(scope=? OR scope LIKE 'shared_room:%')")
                params.append(clean_sc)
            else:
                clauses.append("scope=?")
                params.append(clean_sc)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(f"DELETE FROM sync_policy_backoff {where}", params)
            return int(cur.rowcount or 0)

    def handle_peer_trust_change(self, peer_node_id: str, *, trust_tier: str = "", revoked: bool = False) -> dict[str, Any]:
        """Immediate circuit-cut on downgrade/revoke, and reset policy-denial backoff on permission change."""
        peer = str(peer_node_id or "").strip().lower()
        now_iso = timestamp()
        cancelled_batches = 0
        revoked_acls = 0
        reset_backoffs = 0
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            c_reset = conn.execute("DELETE FROM sync_policy_backoff WHERE peer_node_id=?", (peer,))
            reset_backoffs = int(c_reset.rowcount or 0)
            if revoked:
                c1 = conn.execute(
                    """
                    UPDATE sync_outbox_batches
                    SET status='cancelled', last_error='peer_revoked', updated_at=?
                    WHERE peer_node_id=? AND status IN ('queued', 'in_flight', 'failed_retry')
                    """,
                    (now_iso, peer),
                )
                cancelled_batches = int(c1.rowcount or 0)
                c2 = conn.execute(
                    "UPDATE sync_room_acl SET revoked_at=? WHERE peer_node_id=? AND revoked_at=''",
                    (now_iso, peer),
                )
                revoked_acls = int(c2.rowcount or 0)
            elif str(trust_tier or "").strip().lower() != "owner_self":
                c1 = conn.execute(
                    """
                    UPDATE sync_outbox_batches
                    SET status='cancelled', last_error='trust_downgraded', updated_at=?
                    WHERE peer_node_id=?
                      AND sync_domain IN ('saber_core', 'saber_memory', 'owner_thread')
                      AND status IN ('queued', 'in_flight', 'failed_retry')
                    """,
                    (now_iso, peer),
                )
                cancelled_batches = int(c1.rowcount or 0)
        return {
            "peer_node_id": peer,
            "cancelled_batches": cancelled_batches,
            "revoked_acls": revoked_acls,
            "reset_backoffs": reset_backoffs,
        }

    # ------------------------------------------------------------------
    # Trust Policy Check (Owner Self vs External Peer)
    # ------------------------------------------------------------------

    def _authorize_peer_domain(
        self,
        conn: sqlite3.Connection,
        *,
        peer_node_id: str,
        trust_tier: str,
        sync_domain: str,
        room_id: str,
        write_intent: bool,
        room_type: str | None = None,
    ) -> tuple[bool, str, str]:
        """Enforce dual-layer trust tier + room ACL (with room_type verification). Returns (allowed, error_code, required_kind)."""
        from . import node_federation

        peer = str(peer_node_id or "").strip().lower()
        tier = str(trust_tier or "").strip().lower()
        domain = str(sync_domain or "").strip().lower()
        room = str(room_id or "").strip()

        if domain not in VALID_SYNC_DOMAINS:
            return False, "invalid_sync_domain", "sync"

        fed_node = None
        if self.federation_store is not None:
            try:
                fed_node = self.federation_store.get_node(peer)
            except Exception:
                fed_node = None
            if fed_node is not None:
                if fed_node.revoked_at:
                    return False, "node_revoked", "sync"
                # Always honor authoritative local federation DB trust_tier over caller hint if lower
                if fed_node.trust_tier != node_federation.TRUST_TIER_OWNER_SELF:
                    tier = fed_node.trust_tier

        if domain in OWNER_ONLY_DOMAINS:
            required_kind = "sync_owner_full"
            if tier != node_federation.TRUST_TIER_OWNER_SELF:
                return False, "external_peer_owner_full_denied", required_kind
            if fed_node is not None and not node_federation.is_kind_allowed_for_node(fed_node, required_kind):
                return False, "sync_owner_full_not_allowed", required_kind
            return True, "", required_kind

        # shared_room domain
        required_kind = "sync_shared_room"
        if not room:
            return False, "missing_room_id", required_kind
        if tier == node_federation.TRUST_TIER_OWNER_SELF:
            if fed_node is not None and not node_federation.is_kind_allowed_for_node(fed_node, required_kind):
                return False, "sync_shared_room_not_allowed", required_kind
            return True, "", required_kind

        # external_peer: strictly require sync_shared_room kind AND active sync_room_acl entry!
        if tier != node_federation.TRUST_TIER_EXTERNAL_PEER:
            return False, "invalid_trust_tier", required_kind
        if fed_node is not None and not node_federation.is_kind_allowed_for_node(fed_node, required_kind):
            return False, "sync_shared_room_not_allowed", required_kind
        acl_mode = self._get_active_room_acl(conn, peer, room, room_type=room_type)
        if acl_mode is None:
            return False, "room_acl_denied", required_kind
        if write_intent and acl_mode != "read_write":
            return False, "room_acl_read_only", required_kind
        return True, "", required_kind

    def _insert_local_op_locked(
        self,
        conn: sqlite3.Connection,
        *,
        clean_type: str,
        clean_id: str,
        clean_kind: str,
        payload: dict[str, Any],
        sync_domain: str,
        eff_room: str,
    ) -> dict[str, Any]:
        """Insert a local op inside an already-open BEGIN IMMEDIATE transaction."""
        payload_json = _canonical_json(payload)
        payload_sha = _sha256_text(payload_json)
        op_id = f"op-{uuid.uuid4().hex[:24]}"
        now_iso = timestamp()

        existing_ver = conn.execute(
            """
            SELECT current_hlc FROM sync_entity_versions
            WHERE sync_domain=? AND room_id=? AND entity_type=? AND entity_id=?
            """,
            (sync_domain, eff_room, clean_type, clean_id),
        ).fetchone()
        parent_hlc = str(existing_ver["current_hlc"]) if existing_ver is not None else ""
        hlc, pt, lc = self.clock.tick()
        self._persist_clock_locked(conn, pt, lc)

        cur = conn.execute(
            """
            INSERT INTO sync_op_log(
                op_id, hlc, origin_node_id, sync_domain, room_id,
                entity_type, entity_id, op_kind, parent_hlc,
                payload_json, payload_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                op_id,
                hlc,
                self._local_node_id,
                sync_domain,
                eff_room,
                clean_type,
                clean_id,
                clean_kind,
                parent_hlc,
                payload_json,
                payload_sha,
                now_iso,
            ),
        )
        local_seq = int(cur.lastrowid or 0)
        conn.execute(
            """
            INSERT OR IGNORE INTO sync_applied_ops(op_id, origin_node_id, hlc, sync_domain, applied_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (op_id, self._local_node_id, hlc, sync_domain, now_iso),
        )
        is_deleted = 1 if clean_kind == "tombstone" else 0
        conn.execute(
            """
            INSERT INTO sync_entity_versions(
                sync_domain, room_id, entity_type, entity_id, field_name,
                current_hlc, origin_node_id, last_op_id, payload_json, payload_sha256,
                deleted, deleted_at, updated_at
            ) VALUES (?, ?, ?, ?, '*', ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sync_domain, room_id, entity_type, entity_id) DO UPDATE SET
                current_hlc=excluded.current_hlc,
                origin_node_id=excluded.origin_node_id,
                last_op_id=excluded.last_op_id,
                payload_json=excluded.payload_json,
                payload_sha256=excluded.payload_sha256,
                deleted=excluded.deleted,
                deleted_at=excluded.deleted_at,
                updated_at=excluded.updated_at
            """,
            (
                sync_domain,
                eff_room,
                clean_type,
                clean_id,
                hlc,
                self._local_node_id,
                op_id,
                payload_json,
                payload_sha,
                is_deleted,
                now_iso if is_deleted else "",
                now_iso,
            ),
        )
        return {
            "ok": True,
            "local_seq": local_seq,
            "op_id": op_id,
            "hlc": hlc,
            "origin_node_id": self._local_node_id,
            "sync_domain": sync_domain,
            "room_id": eff_room,
            "entity_type": clean_type,
            "entity_id": clean_id,
            "op_kind": clean_kind,
            "parent_hlc": parent_hlc,
            "payload_sha256": payload_sha,
            "created_at": now_iso,
        }

    # ------------------------------------------------------------------
    # Frozen Public API #1: record_local_op
    # ------------------------------------------------------------------

    def record_local_op(
        self,
        entity_type: str,
        entity_id: str,
        op_kind: str,
        payload: dict[str, Any],
        scope: str = SCOPE_OWNER_FULL,
        room_id: str = "",
    ) -> dict[str, Any]:
        """Record a local entity mutation into sync_op_log + sync_entity_versions atomically."""
        clean_type = str(entity_type or "").strip().lower()
        clean_id = str(entity_id or "").strip()
        clean_kind = str(op_kind or "").strip().lower()
        clean_room = str(room_id or "").strip()

        if not clean_type or not clean_id:
            raise Fault(400, "entity_type 与 entity_id 不能为空")
        if clean_kind not in VALID_OP_KINDS:
            raise Fault(400, f"不支持的同步操作类型 op_kind：{op_kind!r}")
        if not isinstance(payload, dict):
            raise Fault(400, "payload 须为 JSON 对象")

        sync_domain = _resolve_sync_domain(clean_type, scope, clean_room)
        if sync_domain == DOMAIN_SABER_CORE:
            block_key = str(payload.get("block_key") or clean_id).strip().lower()
            if clean_id.lower() in EXCLUDED_CORE_BLOCKS or block_key in EXCLUDED_CORE_BLOCKS:
                raise Fault(400, f"{block_key or clean_id} 属于本机安全专属核心块，严禁参与跨机同步")

        eff_payload = payload
        if clean_type in PROJECT_MEMORY_INDEX_ENTITY_TYPES:
            eff_payload = _sanitize_project_memory_index_payload(payload, entity_id=clean_id)
        elif clean_type in HANDOFF_META_ENTITY_TYPES:
            eff_payload = _sanitize_handoff_meta_payload(payload, entity_id=clean_id)

        eff_room = clean_room if sync_domain == DOMAIN_SHARED_ROOM else ""

        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            result = self._insert_local_op_locked(
                conn,
                clean_type=clean_type,
                clean_id=clean_id,
                clean_kind=clean_kind,
                payload=eff_payload,
                sync_domain=sync_domain,
                eff_room=eff_room,
            )

        self._publish_event(
            "sync.queued",
            {"op_id": result["op_id"], "sync_domain": sync_domain, "entity_type": clean_type},
        )
        self._bg_wake.set()
        return result

    # ------------------------------------------------------------------
    # Read Helpers (Entities & Heartbeat Digests)
    # ------------------------------------------------------------------

    def get_entity_state(
        self,
        entity_type: str,
        entity_id: str,
        *,
        sync_domain: str | None = None,
        room_id: str | None = None,
    ) -> dict[str, Any] | None:
        clean_type = str(entity_type).strip().lower()
        clean_id = str(entity_id).strip()
        with closing(self._connect()) as conn:
            if sync_domain is not None:
                clean_dom = str(sync_domain).strip().lower()
                eff_room = str(room_id or "").strip() if clean_dom == DOMAIN_SHARED_ROOM else ""
                row = conn.execute(
                    """
                    SELECT * FROM sync_entity_versions
                    WHERE sync_domain=? AND room_id=? AND entity_type=? AND entity_id=?
                    """,
                    (clean_dom, eff_room, clean_type, clean_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM sync_entity_versions
                    WHERE entity_type=? AND entity_id=?
                    ORDER BY CASE WHEN sync_domain='shared_room' THEN 1 ELSE 0 END, current_hlc DESC
                    LIMIT 1
                    """,
                    (clean_type, clean_id),
                ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            payload = {}
        return {
            "entity_type": row["entity_type"],
            "entity_id": row["entity_id"],
            "sync_domain": row["sync_domain"],
            "room_id": row["room_id"],
            "current_hlc": row["current_hlc"],
            "origin_node_id": row["origin_node_id"],
            "last_op_id": row["last_op_id"],
            "payload": payload,
            "payload_sha256": row["payload_sha256"],
            "deleted": bool(row["deleted"]),
            "deleted_at": row["deleted_at"],
            "updated_at": row["updated_at"],
        }

    def list_entity_states(
        self,
        entity_type: str | None = None,
        *,
        sync_domain: str | None = None,
        room_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if entity_type:
            clauses.append("entity_type=?")
            params.append(str(entity_type).strip().lower())
        if sync_domain:
            clauses.append("sync_domain=?")
            params.append(str(sync_domain).strip().lower())
        if room_id is not None:
            clauses.append("room_id=?")
            params.append(str(room_id).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM sync_entity_versions {where} ORDER BY updated_at DESC",
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except ValueError:
                payload = {}
            out.append({
                "entity_type": row["entity_type"],
                "entity_id": row["entity_id"],
                "sync_domain": row["sync_domain"],
                "room_id": row["room_id"],
                "current_hlc": row["current_hlc"],
                "origin_node_id": row["origin_node_id"],
                "last_op_id": row["last_op_id"],
                "payload": payload,
                "deleted": bool(row["deleted"]),
                "updated_at": row["updated_at"],
            })
        return out

    def build_sync_digests_for_peer(self, peer_node_id: str, trust_tier: str) -> dict[str, dict[str, Any]]:
        """Build privacy-isolated, post-epoch sync head digests strictly honoring peer policy."""
        peer = str(peer_node_id or "").strip().lower()
        tier = str(trust_tier or "").strip().lower()
        digests: dict[str, dict[str, Any]] = {}
        epoch_seq = self.epoch_op_seq
        with closing(self._connect()) as conn:
            if tier == "owner_self":
                for dom in (DOMAIN_SABER_CORE, DOMAIN_SABER_MEMORY, DOMAIN_OWNER_THREAD):
                    allowed, _, _ = self._authorize_peer_domain(
                        conn,
                        peer_node_id=peer,
                        trust_tier=tier,
                        sync_domain=dom,
                        room_id="",
                        write_intent=False,
                    )
                    if not allowed:
                        continue
                    row = conn.execute(
                        "SELECT MAX(local_seq) AS head_seq, MAX(hlc) AS head_hlc "
                        "FROM sync_op_log WHERE sync_domain=? AND local_seq>?",
                        (dom, epoch_seq),
                    ).fetchone()
                    if row is not None and row["head_seq"]:
                        digests[dom] = {
                            "head_seq": int(row["head_seq"]),
                            "head_hlc": str(row["head_hlc"] or ""),
                        }
                room_rows = conn.execute(
                    """
                    SELECT room_id, MAX(local_seq) AS head_seq, MAX(hlc) AS head_hlc
                    FROM sync_op_log WHERE sync_domain=? AND room_id<>'' AND local_seq>?
                    GROUP BY room_id
                    """,
                    (DOMAIN_SHARED_ROOM, epoch_seq),
                ).fetchall()
                for rr in room_rows:
                    rid = str(rr["room_id"])
                    allowed, _, _ = self._authorize_peer_domain(
                        conn,
                        peer_node_id=peer,
                        trust_tier=tier,
                        sync_domain=DOMAIN_SHARED_ROOM,
                        room_id=rid,
                        write_intent=False,
                    )
                    if not allowed:
                        continue
                    digests[f"{DOMAIN_SHARED_ROOM}:{rid}"] = {
                        "head_seq": int(rr["head_seq"]),
                        "head_hlc": str(rr["head_hlc"] or ""),
                    }
            else:
                # external_peer: NEVER expose owner_self domains or unauthorized rooms!
                acl_rows = conn.execute(
                    "SELECT DISTINCT room_id FROM sync_room_acl WHERE peer_node_id=? AND revoked_at=''",
                    (peer,),
                ).fetchall()
                for ar in acl_rows:
                    rid = str(ar["room_id"])
                    allowed, _, _ = self._authorize_peer_domain(
                        conn,
                        peer_node_id=peer,
                        trust_tier=tier,
                        sync_domain=DOMAIN_SHARED_ROOM,
                        room_id=rid,
                        write_intent=False,
                    )
                    if not allowed:
                        continue
                    row = conn.execute(
                        """
                        SELECT MAX(local_seq) AS head_seq, MAX(hlc) AS head_hlc
                        FROM sync_op_log WHERE sync_domain=? AND room_id=? AND local_seq>?
                        """,
                        (DOMAIN_SHARED_ROOM, rid, epoch_seq),
                    ).fetchone()
                    if row is not None and row["head_seq"]:
                        digests[f"{DOMAIN_SHARED_ROOM}:{rid}"] = {
                            "head_seq": int(row["head_seq"]),
                            "head_hlc": str(row["head_hlc"] or ""),
                        }
        return digests

    def note_remote_digests(
        self,
        peer_node_id: str,
        digests: dict[str, Any],
        *,
        trust_tier: str,
        auto_pull: bool = True,
        now: float | None = None,
    ) -> list[tuple[str, str]]:
        """Record remote head digests from heartbeats and schedule async pull when remote seq is ahead."""
        if not isinstance(digests, dict):
            return []
        peer = str(peer_node_id or "").strip().lower()
        tier = str(trust_tier or "").strip().lower()
        ts_now = time.time() if now is None else float(now)
        ahead_domains: list[tuple[str, str]] = []
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for key, info in list(digests.items())[:64]:
                if not isinstance(info, dict):
                    continue
                head_hlc = str(info.get("head_hlc") or "").strip()[:96]
                raw_seq = info.get("head_seq")
                head_seq = 0
                if not isinstance(raw_seq, bool) and raw_seq is not None:
                    try:
                        head_seq = max(0, int(raw_seq))
                    except (TypeError, ValueError):
                        head_seq = 0
                if ":" in key:
                    dom, rid = key.split(":", 1)
                else:
                    dom, rid = key, ""
                eff_room = rid if dom == DOMAIN_SHARED_ROOM else ""
                allowed, _, _ = self._authorize_peer_domain(
                    conn,
                    peer_node_id=peer,
                    trust_tier=tier,
                    sync_domain=dom,
                    room_id=eff_room,
                    write_intent=False,
                )
                if not allowed:
                    continue
                cur_row = conn.execute(
                    """
                    SELECT last_pulled_remote_seq, last_remote_head_seq, last_remote_head_hlc
                    FROM sync_peer_cursors
                    WHERE peer_node_id=? AND sync_domain=? AND room_id=?
                    """,
                    (peer, dom, eff_room),
                ).fetchone()
                prev_pulled = int(cur_row["last_pulled_remote_seq"]) if cur_row is not None else 0
                prev_hlc = str(cur_row["last_remote_head_hlc"] or "") if cur_row is not None else ""
                # Clamp digest head_seq to prevent bogus 10^18 digest poisoning while still detecting real lag.
                bounded_head_seq = min(head_seq, prev_pulled + MAX_REMOTE_SEQ_STEP) if head_seq > 0 else 0
                conn.execute(
                    """
                    INSERT INTO sync_peer_cursors(
                        peer_node_id, sync_domain, room_id, last_remote_head_seq, last_remote_head_hlc
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(peer_node_id, sync_domain, room_id) DO UPDATE SET
                        last_remote_head_seq=CASE WHEN excluded.last_remote_head_seq > sync_peer_cursors.last_remote_head_seq
                            THEN excluded.last_remote_head_seq ELSE sync_peer_cursors.last_remote_head_seq END,
                        last_remote_head_hlc=CASE WHEN excluded.last_remote_head_hlc<>''
                            THEN excluded.last_remote_head_hlc ELSE sync_peer_cursors.last_remote_head_hlc END
                    """,
                    (peer, dom, eff_room, bounded_head_seq, head_hlc),
                )
                if (head_seq > prev_pulled) or (head_hlc and head_hlc > prev_hlc and prev_pulled == 0):
                    ahead_domains.append((dom, eff_room))

        if ahead_domains and auto_pull:
            now_mono = time.monotonic()
            to_pull_now: list[tuple[str, str]] = []
            with self._lock:
                for dom, eff_room in ahead_domains:
                    scope_key = _scope_for_domain(dom, eff_room)
                    if self.is_policy_blocked(peer, scope_key, now=ts_now):
                        continue
                    pk = (peer, dom, eff_room)
                    self._pending_auto_pulls[pk] = now_mono
                    last_at = self._last_auto_pull_at.get(pk, 0.0)
                    if (now_mono - last_at) >= AUTO_PULL_DEBOUNCE_SECONDS:
                        self._last_auto_pull_at[pk] = now_mono
                        to_pull_now.append((dom, eff_room))
            if to_pull_now:
                self._bg_wake.set()
            if to_pull_now and self.peer_transport is not None:
                threading.Thread(
                    target=self._execute_async_pulls,
                    args=(peer, to_pull_now),
                    name=f"avalon-sync-pull-{peer[:12]}",
                    daemon=True,
                ).start()
        return ahead_domains

    def _inspect_and_record_policy_denial(
        self,
        peer_node_id: str,
        scope: str,
        delivery: Any,
        *,
        before_count: int,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Inspect a transport delivery result for policy denial and ensure backoff is recorded once."""
        denied = False
        err_code = ""
        if isinstance(delivery, dict):
            if delivery.get("policy_denied"):
                denied = True
                err_code = str(delivery.get("error_code") or delivery.get("error") or "policy_denied")
            elif _is_policy_denied_code(delivery.get("error_code")):
                denied = True
                err_code = str(delivery.get("error_code"))
            else:
                inline = delivery.get("inline_reply")
                if isinstance(inline, dict):
                    if inline.get("policy_denied") or _is_policy_denied_code(inline.get("error_code")):
                        denied = True
                        err_code = str(inline.get("error_code") or inline.get("error") or "policy_denied")
        if not denied:
            return False, ""
        ts = time.time() if now is None else float(now)
        cur_info = self.get_policy_backoff(peer_node_id, scope, now=ts)
        after_count = int(cur_info["denial_count"]) if isinstance(cur_info, dict) else 0
        if after_count <= before_count:
            self.record_policy_denial(peer_node_id, scope, err_code or "policy_denied", now=ts)
        elif now is not None and isinstance(cur_info, dict):
            # Align blocked_until to caller's deterministic clock when `now` was injected.
            aligned_until = ts + float(cur_info["backoff_seconds"])
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE sync_policy_backoff SET blocked_until=? WHERE peer_node_id=? AND scope=?",
                    (aligned_until, str(peer_node_id).strip().lower(), str(scope).strip().lower()),
                )
        return True, err_code or "policy_denied"

    def autopull_peer_domain(
        self,
        peer_node_id: str,
        sync_domain: str,
        room_id: str = "",
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Execute a single guarded autopull for `(peer_node_id, sync_domain, room_id)` honoring policy circuit breaker."""
        peer = str(peer_node_id or "").strip().lower()
        dom = str(sync_domain or "").strip().lower()
        rid = str(room_id or "").strip() if dom == DOMAIN_SHARED_ROOM else ""
        scope_key = _scope_for_domain(dom, rid)
        ts = time.time() if now is None else float(now)

        if self.peer_transport is None:
            return {"ok": False, "attempted": False, "reason": "no_transport"}
        if self.is_policy_blocked(peer, scope_key, now=ts):
            return {
                "ok": False,
                "attempted": False,
                "skipped_backoff": True,
                "policy_blocked": True,
                "scope": scope_key,
                "backoff": self.get_policy_backoff(peer, scope_key, now=ts),
            }

        with closing(self._connect()) as conn:
            c_row = conn.execute(
                """
                SELECT last_pulled_remote_seq, last_remote_head_seq
                FROM sync_peer_cursors
                WHERE peer_node_id=? AND sync_domain=? AND room_id=?
                """,
                (peer, dom, rid),
            ).fetchone()
            after_remote = int(c_row["last_pulled_remote_seq"]) if c_row is not None else 0
            remote_head = int(c_row["last_remote_head_seq"]) if c_row is not None else 0
        if remote_head > 0 and after_remote >= remote_head:
            return {"ok": True, "attempted": False, "reason": "up_to_date"}

        before_info = self.get_policy_backoff(peer, scope_key, now=ts)
        before_count = int(before_info["denial_count"]) if isinstance(before_info, dict) else 0
        pull_env = {
            "type": "sync_pull",
            "sync_proto": SYNC_PROTO_VERSION,
            "req_id": f"autopull-{uuid.uuid4().hex[:14]}",
            "sync_domain": dom,
            "room_id": rid,
            "after_seq": after_remote,
            "max_ops": DEFAULT_MAX_BATCH_OPS,
            "max_bytes": MAX_SYNC_BATCH_BYTES,
        }
        try:
            delivery = self.peer_transport.send_envelope(peer, pull_env)
        except Exception as exc:
            err_str = str(exc)
            if (isinstance(exc, Fault) and exc.status == 403) or _is_policy_denied_code(err_str):
                info = self.record_policy_denial(peer, scope_key, err_str[:128] or "policy_denied", now=ts)
                return {
                    "ok": False,
                    "attempted": True,
                    "policy_denied": True,
                    "error": err_str,
                    "backoff": info,
                }
            return {"ok": False, "attempted": True, "error": f"{type(exc).__name__}: {exc}"}

        denied, err_code = self._inspect_and_record_policy_denial(
            peer,
            scope_key,
            delivery,
            before_count=before_count,
            now=ts,
        )
        if denied:
            return {
                "ok": False,
                "attempted": True,
                "policy_denied": True,
                "error_code": err_code,
                "backoff": self.get_policy_backoff(peer, scope_key, now=ts),
            }
        return {"ok": True, "attempted": True, "delivery": delivery}

    def _execute_async_pulls(self, peer_node_id: str, domains: list[tuple[str, str]]) -> None:
        if self.peer_transport is None:
            return
        # Short coalescing window (250ms) avoids tearing mid-burst local writes and skips redundant
        # pulls if the remote peer already pushed the delta directly in the meantime.
        if self._bg_stop.wait(0.25):
            return
        for dom, rid in domains:
            if self._bg_stop.is_set():
                return
            try:
                self.autopull_peer_domain(peer_node_id, dom, rid)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Frozen Public API #2: get_status
    # ------------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        """Return sync engine health, local HLC, per-peer cursors, open conflicts, and pending outbox."""
        with closing(self._connect()) as conn:
            conflict_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM sync_conflicts WHERE status='open'"
            ).fetchone()
            conflict_count = int(conflict_row["cnt"]) if conflict_row is not None else 0

            outbox_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM sync_outbox_batches WHERE status IN ('queued', 'in_flight', 'failed_retry')"
            ).fetchone()
            pending_outbox_batches = int(outbox_row["cnt"]) if outbox_row is not None else 0

            head_by_domain: dict[tuple[str, str], int] = {}
            for r in conn.execute(
                "SELECT sync_domain, room_id, MAX(local_seq) AS mx FROM sync_op_log GROUP BY sync_domain, room_id"
            ).fetchall():
                head_by_domain[(str(r["sync_domain"]), str(r["room_id"]))] = int(r["mx"] or 0)

            cursor_rows = conn.execute("SELECT * FROM sync_peer_cursors").fetchall()
            cursors_by_peer: dict[str, list[sqlite3.Row]] = {}
            for cr in cursor_rows:
                cursors_by_peer.setdefault(str(cr["peer_node_id"]), []).append(cr)

            acl_rows = conn.execute(
                "SELECT peer_node_id, room_id FROM sync_room_acl WHERE revoked_at=''"
            ).fetchall()
            acls_by_peer: dict[str, set[str]] = {}
            for ar in acl_rows:
                acls_by_peer.setdefault(str(ar["peer_node_id"]), set()).add(str(ar["room_id"]))

            outbox_by_peer: dict[str, int] = {}
            for ob in conn.execute(
                """
                SELECT peer_node_id, COUNT(*) AS cnt FROM sync_outbox_batches
                WHERE status IN ('queued', 'in_flight', 'failed_retry')
                GROUP BY peer_node_id
                """
            ).fetchall():
                outbox_by_peer[str(ob["peer_node_id"])] = int(ob["cnt"] or 0)

            fed_nodes_map: dict[str, Any] = {}
            if self.federation_store is not None:
                try:
                    for n in self.federation_store.list_nodes():
                        if getattr(n, "role", "") != "hub" and not getattr(n, "revoked_at", ""):
                            fed_nodes_map[str(n.node_id).strip().lower()] = n
                except Exception:
                    pass

            all_peer_ids = sorted(set(fed_nodes_map.keys()) | set(cursors_by_peer.keys()) | set(acls_by_peer.keys()))
            peers_out: list[dict[str, Any]] = []
            total_unsynced_ops = 0

            for pid in all_peer_ids:
                fnode = fed_nodes_map.get(pid)
                tier = str(getattr(fnode, "trust_tier", "") or "external_peer").strip().lower()
                if tier == "owner_self":
                    scope_label = SCOPE_OWNER_FULL
                    eligible_targets = list(head_by_domain.keys())
                else:
                    rooms = sorted(acls_by_peer.get(pid, set()))
                    scope_label = SCOPE_SHARED_ROOM if rooms else "none"
                    eligible_targets = [(DOMAIN_SHARED_ROOM, rid) for rid in rooms]

                p_cursors = cursors_by_peer.get(pid, [])
                cursor_map = {(str(c["sync_domain"]), str(c["room_id"])): c for c in p_cursors}
                max_cursor_seq = max((int(c["last_pushed_local_seq"] or 0) for c in p_cursors), default=0)
                last_sync_at = max((str(c["last_sync_at"] or "") for c in p_cursors), default="")
                last_error = next((str(c["last_error"]) for c in p_cursors if c["last_error"]), "")

                peer_unsynced = 0
                epoch_floor = self.epoch_op_seq
                for dom, rid in eligible_targets:
                    head_seq = head_by_domain.get((dom, rid), 0)
                    c_row = cursor_map.get((dom, rid))
                    pushed = max(int(c_row["last_pushed_local_seq"]) if c_row is not None else 0, epoch_floor)
                    if head_seq > pushed:
                        cnt_row = conn.execute(
                            """
                            SELECT COUNT(*) AS cnt FROM sync_op_log
                            WHERE sync_domain=? AND room_id=? AND local_seq>? AND origin_node_id<>?
                            """,
                            (dom, rid, pushed, pid),
                        ).fetchone()
                        peer_unsynced += int(cnt_row["cnt"] or 0) if cnt_row is not None else 0

                peer_pending = max(outbox_by_peer.get(pid, 0), peer_unsynced)
                total_unsynced_ops += peer_unsynced
                if scope_label == "none":
                    p_status = "restricted"
                elif last_error:
                    p_status = "error"
                elif peer_pending > 0:
                    p_status = "pending"
                else:
                    p_status = "synced"

                peers_out.append({
                    "node_id": pid,
                    "display_name": str(getattr(fnode, "display_name", "") or pid),
                    "trust_tier": tier,
                    "scope": scope_label,
                    "cursor_seq": max_cursor_seq,
                    "pending_outbox": peer_pending,
                    "last_sync_at": last_sync_at,
                    "status": p_status,
                })

        return {
            "ok": True,
            "enabled": True,
            "local_node_id": self._local_node_id,
            "local_hlc": self.clock.current_hlc(),
            "background_running": bool(self._bg_thread is not None and self._bg_thread.is_alive()),
            "sync_epoch_v36": dict(self._epoch_v36),
            "policy_backoffs": self.get_policy_backoff(),
            "peers": peers_out,
            "conflict_count": conflict_count,
            "pending_outbox": max(pending_outbox_batches, total_unsynced_ops),
        }

    # ------------------------------------------------------------------
    # Frozen Public API #3 & #4: list_conflicts / resolve_conflict
    # ------------------------------------------------------------------

    def list_conflicts(self, limit: int = 50, *, status: str | None = None) -> list[dict[str, Any]]:
        eff_limit = max(1, min(int(limit), 200))
        with closing(self._connect()) as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM sync_conflicts WHERE status=? ORDER BY created_at DESC LIMIT ?",
                    (str(status).strip().lower(), eff_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM sync_conflicts ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END, created_at DESC LIMIT ?",
                    (eff_limit,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                winner_snap = json.loads(r["winner_snapshot_json"] or "{}")
            except ValueError:
                winner_snap = {}
            try:
                loser_snap = json.loads(r["loser_snapshot_json"] or "{}")
            except ValueError:
                loser_snap = {}
            winner_is_local = str(r["winner_node_id"]) == self._local_node_id
            local_hlc = r["winner_hlc"] if winner_is_local else r["loser_hlc"]
            remote_hlc = r["loser_hlc"] if winner_is_local else r["winner_hlc"]
            peer_node_id = r["loser_node_id"] if winner_is_local else r["winner_node_id"]
            out.append({
                "conflict_id": r["conflict_id"],
                "sync_domain": r["sync_domain"],
                "room_id": r["room_id"],
                "entity_type": r["entity_type"],
                "entity_id": r["entity_id"],
                "field_name": r["field_name"],
                "peer_node_id": peer_node_id,
                "local_hlc": local_hlc,
                "remote_hlc": remote_hlc,
                "winner_op_id": r["winner_op_id"],
                "winner_hlc": r["winner_hlc"],
                "winner_node_id": r["winner_node_id"],
                "winner_snapshot": winner_snap,
                "loser_op_id": r["loser_op_id"],
                "loser_hlc": r["loser_hlc"],
                "loser_node_id": r["loser_node_id"],
                "loser_snapshot": loser_snap,
                "status": r["status"],
                "created_at": r["created_at"],
                "resolved_at": r["resolved_at"],
            })
        return out

    def resolve_conflict(
        self,
        conflict_id: str,
        resolution: str = "keep_local",
        *,
        merged_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically resolve an open LWW conflict in a single SQLite transaction and replay state locally."""
        cid = str(conflict_id or "").strip()
        res_mode = str(resolution or "keep_local").strip().lower()
        valid_modes = {
            "keep_local",
            "keep_remote",
            "keep_winner",
            "restore_loser",
            "merge",
            "merged",
            "dismiss",
        }
        if not cid:
            raise Fault(400, "conflict_id 不能为空")
        if res_mode not in valid_modes:
            raise Fault(400, f"无效的冲突解决策略：{resolution!r}")

        playback_record: dict[str, Any] | None = None
        emitted_op: dict[str, Any] | None = None

        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM sync_conflicts WHERE conflict_id=?", (cid,)).fetchone()
            if row is None:
                raise Fault(404, f"找不到同步冲突记录：{cid}")
            try:
                winner_snap = json.loads(row["winner_snapshot_json"] or "{}")
            except ValueError:
                winner_snap = {}
            try:
                loser_snap = json.loads(row["loser_snapshot_json"] or "{}")
            except ValueError:
                loser_snap = {}

            winner_is_local = str(row["winner_node_id"]) == self._local_node_id
            loser_is_local = str(row["loser_node_id"]) == self._local_node_id

            chosen_payload: dict[str, Any] | None = None
            new_status = "resolved_keep_winner"
            if res_mode == "keep_local":
                chosen_payload = winner_snap if winner_is_local else (loser_snap if loser_is_local else winner_snap)
                new_status = "resolved_keep_local"
            elif res_mode == "keep_remote":
                chosen_payload = loser_snap if winner_is_local else winner_snap
                new_status = "resolved_keep_remote"
            elif res_mode == "keep_winner":
                chosen_payload = winner_snap
                new_status = "resolved_keep_winner"
            elif res_mode == "restore_loser":
                chosen_payload = loser_snap
                new_status = "resolved_restore_loser"
            elif res_mode in {"merge", "merged"}:
                if not isinstance(merged_payload, dict):
                    raise Fault(400, "merged 冲突解决策略必须提供 merged_payload 对象")
                chosen_payload = dict(merged_payload)
                new_status = "resolved_merged"
            elif res_mode == "dismiss":
                chosen_payload = None
                new_status = "dismissed"

            if str(row["status"]) == new_status and res_mode not in {"merge", "merged"}:
                return {
                    "ok": True,
                    "conflict_id": cid,
                    "resolution": res_mode,
                    "status": new_status,
                    "resolved_at": str(row["resolved_at"] or ""),
                    "emitted_op": None,
                    "idempotent": True,
                }

            now_iso = timestamp()
            sync_domain = str(row["sync_domain"])
            eff_room = str(row["room_id"] or "") if sync_domain == DOMAIN_SHARED_ROOM else ""
            entity_type = str(row["entity_type"])
            entity_id = str(row["entity_id"])

            if isinstance(chosen_payload, dict) and sync_domain == DOMAIN_SABER_CORE:
                block_key = str(chosen_payload.get("block_key") or entity_id).strip().lower()
                if entity_id.lower() in EXCLUDED_CORE_BLOCKS or block_key in EXCLUDED_CORE_BLOCKS:
                    raise Fault(400, f"{block_key or entity_id} 属于本机安全专属核心块，严禁参与跨机同步")

            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE sync_conflicts SET status=?, resolved_at=? WHERE conflict_id=?",
                    (new_status, now_iso, cid),
                )
                if isinstance(chosen_payload, dict):
                    emitted_op = self._insert_local_op_locked(
                        conn,
                        clean_type=entity_type,
                        clean_id=entity_id,
                        clean_kind="upsert",
                        payload=chosen_payload,
                        sync_domain=sync_domain,
                        eff_room=eff_room,
                    )
                    playback_record = {
                        "op_id": emitted_op["op_id"],
                        "hlc": emitted_op["hlc"],
                        "origin_node_id": self._local_node_id,
                        "sync_domain": sync_domain,
                        "room_id": eff_room,
                        "entity_type": entity_type,
                        "entity_id": entity_id,
                        "op_kind": "upsert",
                        "op_type": "upsert",
                        "payload": chosen_payload,
                        "caller_tier": "owner_self",
                        "source_node_id": self._local_node_id,
                    }

        if emitted_op is not None:
            self._publish_event(
                "sync.queued",
                {"op_id": emitted_op["op_id"], "sync_domain": str(row["sync_domain"]), "entity_type": str(row["entity_type"])},
            )
            self._bg_wake.set()
        if playback_record is not None:
            self._playback_remote_op(playback_record)

        return {
            "ok": True,
            "conflict_id": cid,
            "resolution": res_mode,
            "status": new_status,
            "resolved_at": now_iso,
            "emitted_op": emitted_op,
        }

    # ------------------------------------------------------------------
    # Frozen Public API #5: trigger_sync (Outbound Push + Offline Catch-Up)
    # ------------------------------------------------------------------

    def _collect_pending_ops_for_peer(
        self,
        conn: sqlite3.Connection,
        *,
        peer_node_id: str,
        trust_tier: str,
        sync_domain: str,
        room_id: str,
        after_seq: int,
        limit: int = DEFAULT_MAX_BATCH_OPS,
        include_pre_epoch: bool = False,
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Collect outgoing post-epoch ops excluding origin echo, applying external_peer PRIVATE_MATERIAL redaction."""
        eff_after = int(after_seq) if include_pre_epoch else max(int(after_seq), self.epoch_op_seq)
        rows = conn.execute(
            """
            SELECT * FROM sync_op_log
            WHERE sync_domain=? AND room_id=? AND local_seq>? AND origin_node_id<>?
            ORDER BY local_seq ASC
            LIMIT ?
            """,
            (sync_domain, room_id, eff_after, peer_node_id, max(1, min(int(limit), 200))),
        ).fetchall()
        ops: list[dict[str, Any]] = []
        redacted_count = 0
        highest_seen_seq = eff_after
        for r in rows:
            highest_seen_seq = max(highest_seen_seq, int(r["local_seq"]))
            if r["sync_domain"] == DOMAIN_SABER_CORE and str(r["entity_id"]).lower() in EXCLUDED_CORE_BLOCKS:
                continue
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except ValueError:
                payload = {}
            if r["sync_domain"] == DOMAIN_SABER_CORE and isinstance(payload, dict):
                if str(payload.get("block_key") or "").strip().lower() in EXCLUDED_CORE_BLOCKS:
                    continue
            payload_sha = str(r["payload_sha256"])
            if trust_tier != "owner_self":
                clean_payload, was_redacted = sanitize_payload_for_external(payload)
                if was_redacted:
                    redacted_count += 1
                    payload = clean_payload
                    payload_sha = _sha256_text(_canonical_json(payload))
            ops.append({
                "local_seq": int(r["local_seq"]),
                "op_id": str(r["op_id"]),
                "hlc": str(r["hlc"]),
                "origin_node_id": str(r["origin_node_id"]),
                "sync_domain": str(r["sync_domain"]),
                "room_id": str(r["room_id"]),
                "entity_type": str(r["entity_type"]),
                "entity_id": str(r["entity_id"]),
                "op_kind": str(r["op_kind"]),
                "parent_hlc": str(r["parent_hlc"]),
                "payload": payload,
                "payload_sha256": payload_sha,
            })
        return ops, highest_seen_seq, redacted_count

    def _domains_for_peer(
        self,
        conn: sqlite3.Connection,
        *,
        peer_node_id: str,
        trust_tier: str,
        scope_filter: str | None = None,
    ) -> list[tuple[str, str]]:
        """Return permitted `(sync_domain, room_id)` pairs for outbound sync to a peer."""
        clean_scope = str(scope_filter or "").strip().lower()
        targets: list[tuple[str, str]] = []
        if trust_tier == "owner_self":
            if clean_scope in {"", SCOPE_OWNER_FULL}:
                for dom in (DOMAIN_SABER_CORE, DOMAIN_SABER_MEMORY, DOMAIN_OWNER_THREAD):
                    allowed, _, _ = self._authorize_peer_domain(
                        conn,
                        peer_node_id=peer_node_id,
                        trust_tier=trust_tier,
                        sync_domain=dom,
                        room_id="",
                        write_intent=False,
                    )
                    if allowed:
                        targets.append((dom, ""))
            if clean_scope in {"", SCOPE_OWNER_FULL, SCOPE_SHARED_ROOM}:
                room_ids: set[str] = set()
                for rr in conn.execute(
                    "SELECT DISTINCT room_id FROM sync_op_log WHERE sync_domain=? AND room_id<>''",
                    (DOMAIN_SHARED_ROOM,),
                ).fetchall():
                    room_ids.add(str(rr["room_id"]))
                for ar in conn.execute(
                    "SELECT DISTINCT room_id FROM sync_room_acl WHERE revoked_at='' AND room_id<>''"
                ).fetchall():
                    room_ids.add(str(ar["room_id"]))
                for cr in conn.execute(
                    "SELECT DISTINCT room_id FROM sync_peer_cursors WHERE sync_domain=? AND room_id<>''",
                    (DOMAIN_SHARED_ROOM,),
                ).fetchall():
                    room_ids.add(str(cr["room_id"]))
                for rid in sorted(room_ids):
                    allowed, _, _ = self._authorize_peer_domain(
                        conn,
                        peer_node_id=peer_node_id,
                        trust_tier=trust_tier,
                        sync_domain=DOMAIN_SHARED_ROOM,
                        room_id=rid,
                        write_intent=False,
                    )
                    if allowed:
                        targets.append((DOMAIN_SHARED_ROOM, rid))
        else:
            if clean_scope == SCOPE_OWNER_FULL:
                # Hard block: external_peer can never request or trigger owner_full sync.
                return []
            acl_rows = conn.execute(
                "SELECT DISTINCT room_id FROM sync_room_acl WHERE peer_node_id=? AND revoked_at=''",
                (peer_node_id,),
            ).fetchall()
            for ar in acl_rows:
                rid = str(ar["room_id"])
                allowed, _, _ = self._authorize_peer_domain(
                    conn,
                    peer_node_id=peer_node_id,
                    trust_tier=trust_tier,
                    sync_domain=DOMAIN_SHARED_ROOM,
                    room_id=rid,
                    write_intent=False,
                )
                if allowed:
                    targets.append((DOMAIN_SHARED_ROOM, rid))
        return targets

    def trigger_sync(
        self,
        peer_node_id: str | None = None,
        scope: str | None = None,
        *,
        pull: bool = True,
        manual: bool = True,
    ) -> dict[str, Any]:
        """Trigger immediate outbound incremental push (and optional pull) for one or all eligible peers."""
        if scope is not None and str(scope).strip():
            clean_scope = str(scope).strip().lower()
            if clean_scope not in VALID_SCOPES:
                raise Fault(400, f"无效的同步范围 scope：{scope!r}")
        else:
            clean_scope = None

        target_peers: list[tuple[str, str]] = []  # (node_id, trust_tier)
        if peer_node_id:
            pid = str(peer_node_id).strip().lower()
            tier = "external_peer"
            if self.federation_store is not None:
                node = self.federation_store.get_node(pid)
                if node is None:
                    raise Fault(404, f"找不到目标联邦节点：{pid}")
                if node.revoked_at:
                    raise Fault(403, f"目标联邦节点 {pid} 已被吊销")
                tier = node.trust_tier
            else:
                # Standalone mode without federation_store defaults to owner_self unless restricted
                tier = "owner_self"
            if tier != "owner_self" and clean_scope == SCOPE_OWNER_FULL:
                raise Fault(403, "外部协作节点（external_peer）禁止申请 owner_full 同步")
            target_peers.append((pid, tier))
        elif self.federation_store is not None:
            for node in self.federation_store.list_nodes():
                if getattr(node, "role", "") == "hub" or getattr(node, "revoked_at", ""):
                    continue
                if clean_scope == SCOPE_OWNER_FULL and node.trust_tier != "owner_self":
                    continue
                target_peers.append((str(node.node_id).strip().lower(), str(node.trust_tier)))

        if manual:
            # Explicit manual trigger resets policy-denial backoff/circuit breaker for targeted peers/scope.
            for pid, _ in target_peers:
                self.reset_policy_backoff(peer_node_id=pid, scope=clean_scope)

        results: dict[str, dict[str, Any]] = {}
        total_pushed_ops = 0
        total_batches = 0

        for pid, tier in target_peers:
            peer_summary: dict[str, Any] = {
                "node_id": pid,
                "trust_tier": tier,
                "batches_sent": 0,
                "ops_sent": 0,
                "acked_batches": 0,
                "redacted_ops": 0,
                "skipped_backoff": 0,
                "errors": [],
            }
            with closing(self._connect()) as conn:
                domain_pairs = self._domains_for_peer(
                    conn,
                    peer_node_id=pid,
                    trust_tier=tier,
                    scope_filter=clean_scope,
                )

            for dom, rid in domain_pairs:
                scope_key = _scope_for_domain(dom, rid)
                if self.is_policy_blocked(pid, scope_key):
                    peer_summary["skipped_backoff"] += 1
                    continue
                # Loop bounded pages so offline backlog catches up cleanly in <=96 KiB chunks.
                for _page in range(32):
                    if self.is_policy_blocked(pid, scope_key):
                        peer_summary["skipped_backoff"] += 1
                        break
                    with closing(self._connect()) as conn:
                        c_row = conn.execute(
                            "SELECT last_pushed_local_seq FROM sync_peer_cursors WHERE peer_node_id=? AND sync_domain=? AND room_id=?",
                            (pid, dom, rid),
                        ).fetchone()
                        after_seq = int(c_row["last_pushed_local_seq"]) if c_row is not None else 0
                        ops, _, redacted = self._collect_pending_ops_for_peer(
                            conn,
                            peer_node_id=pid,
                            trust_tier=tier,
                            sync_domain=dom,
                            room_id=rid,
                            after_seq=after_seq,
                            limit=DEFAULT_MAX_BATCH_OPS,
                        )
                    if not ops:
                        break

                    batch_id = f"batch-{uuid.uuid4().hex[:16]}"
                    envelope, included = pack_sync_push_envelope(
                        batch_id=batch_id,
                        sync_domain=dom,
                        room_id=rid,
                        ops=ops,
                        has_more=(len(ops) >= DEFAULT_MAX_BATCH_OPS),
                        max_bytes=MAX_SYNC_BATCH_BYTES,
                    )
                    if included <= 0:
                        break
                    chunk_ops = ops[:included]
                    from_seq = int(chunk_ops[0]["local_seq"])
                    to_seq = int(chunk_ops[-1]["local_seq"])
                    now_iso = timestamp()

                    with self._lock, closing(self._connect()) as conn, conn:
                        conn.execute("BEGIN IMMEDIATE")
                        # Reuse/supersede any existing pending retry batch covering the same or older range.
                        existing_batch = conn.execute(
                            """
                            SELECT batch_id, attempts FROM sync_outbox_batches
                            WHERE peer_node_id=? AND sync_domain=? AND room_id=?
                              AND status IN ('queued', 'failed_retry')
                            ORDER BY created_at DESC LIMIT 1
                            """,
                            (pid, dom, rid),
                        ).fetchone()
                        if existing_batch is not None:
                            batch_id = str(existing_batch["batch_id"])
                            envelope["batch_id"] = batch_id
                            next_attempts = int(existing_batch["attempts"] or 0) + 1
                            conn.execute(
                                """
                                UPDATE sync_outbox_batches
                                SET from_local_seq=?, to_local_seq=?, op_count=?, status='in_flight',
                                    attempts=?, next_retry_at=0.0, last_error='', updated_at=?
                                WHERE batch_id=?
                                """,
                                (from_seq, to_seq, included, next_attempts, now_iso, batch_id),
                            )
                            conn.execute(
                                """
                                UPDATE sync_outbox_batches
                                SET status='cancelled', last_error='superseded', updated_at=?
                                WHERE peer_node_id=? AND sync_domain=? AND room_id=?
                                  AND batch_id<>? AND status IN ('queued', 'failed_retry')
                                """,
                                (now_iso, pid, dom, rid, batch_id),
                            )
                        else:
                            next_attempts = 1
                            conn.execute(
                                """
                                INSERT INTO sync_outbox_batches(
                                    batch_id, peer_node_id, sync_domain, room_id,
                                    from_local_seq, to_local_seq, op_count, status,
                                    attempts, next_retry_at, last_error, created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'in_flight', 1, 0.0, '', ?, ?)
                                """,
                                (batch_id, pid, dom, rid, from_seq, to_seq, included, now_iso, now_iso),
                            )

                    if self.peer_transport is None:
                        with self._lock, closing(self._connect()) as conn, conn:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "UPDATE sync_outbox_batches SET status='queued', next_retry_at=?, last_error='no_transport', updated_at=? WHERE batch_id=?",
                                (time.time() + OUTBOX_BACKOFF_SCHEDULE[0], timestamp(), batch_id),
                            )
                        peer_summary["errors"].append("peer_transport_unavailable")
                        break

                    try:
                        before_bk = self.get_policy_backoff(pid, scope_key)
                        before_cnt = int(before_bk["denial_count"]) if isinstance(before_bk, dict) else 0
                        # Live encryption per transmission (fresh monotonic E2EE tx_seq every attempt!).
                        delivery = self.peer_transport.send_envelope(pid, envelope)
                        peer_summary["batches_sent"] += 1
                        peer_summary["ops_sent"] += included
                        peer_summary["redacted_ops"] += redacted
                        total_batches += 1
                        total_pushed_ops += included

                        denied_push, denied_code = self._inspect_and_record_policy_denial(
                            pid,
                            scope_key,
                            delivery,
                            before_count=before_cnt,
                        )
                        if denied_push:
                            peer_summary["errors"].append(f"policy_denied:{denied_code}")
                            break

                        # Check whether inline sync_ack already advanced cursor & marked batch acked.
                        with closing(self._connect()) as conn:
                            b_row = conn.execute(
                                "SELECT status FROM sync_outbox_batches WHERE batch_id=?",
                                (batch_id,),
                            ).fetchone()
                        if b_row is not None and b_row["status"] == "acked":
                            peer_summary["acked_batches"] += 1
                            if not envelope.get("has_more") and included == len(ops):
                                break
                        else:
                            # Async relay delivery: keep in-flight window = 1 to avoid flooding blind relay mailbox.
                            if not delivery.get("inline_replied"):
                                break
                    except Exception as exc:
                        err_text = f"{type(exc).__name__}: {exc}"[:200]
                        if (isinstance(exc, Fault) and exc.status == 403) or _is_policy_denied_code(err_text):
                            self.record_policy_denial(pid, scope_key, err_text[:128])
                        sched_idx = min(max(0, next_attempts - 1), len(OUTBOX_BACKOFF_SCHEDULE) - 1)
                        retry_delay = OUTBOX_BACKOFF_SCHEDULE[sched_idx]
                        new_status = "dead_letter" if next_attempts > len(OUTBOX_BACKOFF_SCHEDULE) else "failed_retry"
                        retry_at = 0.0 if new_status == "dead_letter" else (time.time() + retry_delay)
                        with self._lock, closing(self._connect()) as conn, conn:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                """
                                UPDATE sync_outbox_batches
                                SET status=?, next_retry_at=?, last_error=?, updated_at=?
                                WHERE batch_id=?
                                """,
                                (new_status, retry_at, err_text, timestamp(), batch_id),
                            )
                            conn.execute(
                                """
                                INSERT INTO sync_peer_cursors(peer_node_id, sync_domain, room_id, pending_retry_count, next_retry_at, last_error)
                                VALUES (?, ?, ?, 1, ?, ?)
                                ON CONFLICT(peer_node_id, sync_domain, room_id) DO UPDATE SET
                                    pending_retry_count=sync_peer_cursors.pending_retry_count + 1,
                                    next_retry_at=excluded.next_retry_at,
                                    last_error=excluded.last_error
                                """,
                                (pid, dom, rid, retry_at, err_text),
                            )
                        peer_summary["errors"].append(err_text)
                        break

                # Optional sync_pull catch-up for domains where peer may have newer records.
                if pull and self.peer_transport is not None and not peer_summary["errors"] and not self.is_policy_blocked(pid, scope_key):
                    with closing(self._connect()) as conn:
                        c_row = conn.execute(
                            "SELECT last_pulled_remote_seq FROM sync_peer_cursors WHERE peer_node_id=? AND sync_domain=? AND room_id=?",
                            (pid, dom, rid),
                        ).fetchone()
                        after_remote = int(c_row["last_pulled_remote_seq"]) if c_row is not None else 0
                    pull_env = {
                        "type": "sync_pull",
                        "sync_proto": SYNC_PROTO_VERSION,
                        "req_id": f"pull-{uuid.uuid4().hex[:16]}",
                        "sync_domain": dom,
                        "room_id": rid,
                        "after_seq": after_remote,
                        "max_ops": DEFAULT_MAX_BATCH_OPS,
                        "max_bytes": MAX_SYNC_BATCH_BYTES,
                    }
                    try:
                        before_pull_bk = self.get_policy_backoff(pid, scope_key)
                        before_pull_cnt = int(before_pull_bk["denial_count"]) if isinstance(before_pull_bk, dict) else 0
                        pull_delivery = self.peer_transport.send_envelope(pid, pull_env)
                        denied_pull, denied_pull_code = self._inspect_and_record_policy_denial(
                            pid,
                            scope_key,
                            pull_delivery,
                            before_count=before_pull_cnt,
                        )
                        if denied_pull:
                            peer_summary["errors"].append(f"pull:policy_denied:{denied_pull_code}")
                    except Exception as exc:
                        if (isinstance(exc, Fault) and exc.status == 403) or _is_policy_denied_code(str(exc)):
                            self.record_policy_denial(pid, scope_key, str(exc)[:128])
                        peer_summary["errors"].append(f"pull:{type(exc).__name__}")

            results[pid] = peer_summary

        return {
            "ok": True,
            "triggered_peers": len(target_peers),
            "batches_sent": total_batches,
            "ops_sent": total_pushed_ops,
            "peers": results,
            "status": self.get_status(),
        }

    # ------------------------------------------------------------------
    # Background Sync Driver (Automatic Outbox Retry + Digest-Driven Pull)
    # ------------------------------------------------------------------

    def start_background_loop(self, *, interval_seconds: float = DEFAULT_BACKGROUND_SYNC_INTERVAL) -> None:
        """Start the lightweight background daemon thread for automatic outbox retry and digest-driven pull."""
        with self._lock:
            if self._bg_thread is not None and self._bg_thread.is_alive():
                return
            self._bg_interval = max(1.0, min(float(interval_seconds), 300.0))
            self._bg_stop.clear()
            self._bg_wake.clear()
            self._bg_thread = threading.Thread(
                target=self._background_loop,
                name=f"avalon-sync-bg-{self._local_node_id[:16]}",
                daemon=True,
            )
            self._bg_thread.start()

    def stop_background_loop(self, timeout: float = 3.0) -> None:
        """Cleanly stop the background sync daemon thread."""
        self._bg_stop.set()
        self._bg_wake.set()
        th = self._bg_thread
        if th is not None and th.is_alive():
            th.join(timeout=max(0.2, float(timeout)))
        self._bg_thread = None

    def _background_loop(self) -> None:
        while not self._bg_stop.is_set():
            try:
                self.run_background_tick()
            except Exception:
                pass
            self._bg_wake.wait(timeout=self._bg_interval)
            self._bg_wake.clear()

    def run_background_tick(self, *, now: float | None = None) -> dict[str, Any]:
        """Execute one deterministic background sync cycle (retry due outbox batches + pending auto-pulls)."""
        ts = time.time() if now is None else float(now)
        retried_batches = 0
        pulled_domains = 0
        pushed_peers = 0
        dead_lettered = 0

        if self.peer_transport is None:
            return {
                "ok": True,
                "retried_batches": 0,
                "pulled_domains": 0,
                "pushed_peers": 0,
                "dead_lettered": 0,
            }

        # 1. Retry due failed_retry / queued outbox batches with escalating backoff -> dead_letter.
        with closing(self._connect()) as conn:
            due_rows = conn.execute(
                """
                SELECT * FROM sync_outbox_batches
                WHERE status IN ('queued', 'failed_retry') AND next_retry_at<=?
                ORDER BY next_retry_at ASC, created_at ASC
                LIMIT 16
                """,
                (ts,),
            ).fetchall()

        for row in due_rows:
            if self._bg_stop.is_set():
                break
            bid = str(row["batch_id"])
            pid = str(row["peer_node_id"])
            dom = str(row["sync_domain"])
            rid = str(row["room_id"])
            if self.is_policy_blocked(pid, _scope_for_domain(dom, rid), now=ts):
                continue
            attempts = int(row["attempts"] or 0) + 1

            tier = "owner_self"
            if self.federation_store is not None:
                node = self.federation_store.get_node(pid)
                if node is None or getattr(node, "revoked_at", ""):
                    with self._lock, closing(self._connect()) as conn, conn:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute(
                            "UPDATE sync_outbox_batches SET status='cancelled', last_error='peer_revoked', updated_at=? WHERE batch_id=?",
                            (timestamp(), bid),
                        )
                    continue
                tier = str(node.trust_tier or "external_peer")

            with closing(self._connect()) as conn:
                allowed, auth_err, _ = self._authorize_peer_domain(
                    conn,
                    peer_node_id=pid,
                    trust_tier=tier,
                    sync_domain=dom,
                    room_id=rid,
                    write_intent=False,
                )
                if not allowed:
                    with self._lock, conn:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute(
                            "UPDATE sync_outbox_batches SET status='cancelled', last_error=?, updated_at=? WHERE batch_id=?",
                            (auth_err, timestamp(), bid),
                        )
                    continue
                c_row = conn.execute(
                    "SELECT last_pushed_local_seq FROM sync_peer_cursors WHERE peer_node_id=? AND sync_domain=? AND room_id=?",
                    (pid, dom, rid),
                ).fetchone()
                after_seq = int(c_row["last_pushed_local_seq"]) if c_row is not None else 0
                ops, _, _ = self._collect_pending_ops_for_peer(
                    conn,
                    peer_node_id=pid,
                    trust_tier=tier,
                    sync_domain=dom,
                    room_id=rid,
                    after_seq=after_seq,
                    limit=DEFAULT_MAX_BATCH_OPS,
                )

            if not ops:
                with self._lock, closing(self._connect()) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "UPDATE sync_outbox_batches SET status='acked', last_error='', updated_at=? WHERE batch_id=?",
                        (timestamp(), bid),
                    )
                continue

            envelope, included = pack_sync_push_envelope(
                batch_id=bid,
                sync_domain=dom,
                room_id=rid,
                ops=ops,
                has_more=(len(ops) >= DEFAULT_MAX_BATCH_OPS),
                max_bytes=MAX_SYNC_BATCH_BYTES,
            )
            if included <= 0:
                continue
            chunk_ops = ops[:included]
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE sync_outbox_batches
                    SET from_local_seq=?, to_local_seq=?, op_count=?, status='in_flight',
                        attempts=?, updated_at=?
                    WHERE batch_id=?
                    """,
                    (int(chunk_ops[0]["local_seq"]), int(chunk_ops[-1]["local_seq"]), included, attempts, timestamp(), bid),
                )

            try:
                self.peer_transport.send_envelope(pid, envelope)
                retried_batches += 1
            except Exception as exc:
                err_text = f"{type(exc).__name__}: {exc}"[:200]
                if attempts > len(OUTBOX_BACKOFF_SCHEDULE):
                    new_st = "dead_letter"
                    next_at = 0.0
                    dead_lettered += 1
                else:
                    new_st = "failed_retry"
                    next_at = ts + OUTBOX_BACKOFF_SCHEDULE[min(attempts - 1, len(OUTBOX_BACKOFF_SCHEDULE) - 1)]
                with self._lock, closing(self._connect()) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "UPDATE sync_outbox_batches SET status=?, next_retry_at=?, last_error=?, updated_at=? WHERE batch_id=?",
                        (new_st, next_at, err_text, timestamp(), bid),
                    )
                    conn.execute(
                        """
                        INSERT INTO sync_peer_cursors(peer_node_id, sync_domain, room_id, pending_retry_count, next_retry_at, last_error)
                        VALUES (?, ?, ?, 1, ?, ?)
                        ON CONFLICT(peer_node_id, sync_domain, room_id) DO UPDATE SET
                            pending_retry_count=sync_peer_cursors.pending_retry_count + 1,
                            next_retry_at=excluded.next_retry_at,
                            last_error=excluded.last_error
                        """,
                        (pid, dom, rid, next_at, err_text),
                    )

        # 2. Drain queued auto-pulls recorded from heartbeat sync_digests (strictly honoring policy backoff!).
        with self._lock:
            pending_pulls = list(self._pending_auto_pulls.keys())
            self._pending_auto_pulls.clear()
        for pid, dom, rid in pending_pulls:
            if self._bg_stop.is_set():
                break
            res_ap = self.autopull_peer_domain(pid, dom, rid, now=ts)
            if res_ap.get("attempted"):
                pulled_domains += 1

        # 3. Push fresh unsynced local ops to peers whose retry window is clear.
        status = self.get_status()
        for p_info in status.get("peers") or []:
            if self._bg_stop.is_set():
                break
            if p_info.get("status") != "pending":
                continue
            pid = str(p_info["node_id"])
            with closing(self._connect()) as conn:
                blocked_row = conn.execute(
                    """
                    SELECT 1 FROM sync_outbox_batches
                    WHERE peer_node_id=? AND status IN ('in_flight', 'failed_retry') AND next_retry_at>?
                    LIMIT 1
                    """,
                    (pid, ts),
                ).fetchone()
            if blocked_row is not None:
                continue
            try:
                self.trigger_sync(peer_node_id=pid, pull=False, manual=False)
                pushed_peers += 1
            except Exception:
                pass

        return {
            "ok": True,
            "retried_batches": retried_batches,
            "pulled_domains": pulled_domains,
            "pushed_peers": pushed_peers,
            "dead_lettered": dead_lettered,
        }

    # ------------------------------------------------------------------
    # Real Business Playback (`central.sqlite` Store + Saber Memory Bridge)
    # ------------------------------------------------------------------

    def _playback_thread_participant(
        self,
        store: Any,
        payload: dict[str, Any],
        origin_node: str,
        op_kind: str,
    ) -> bool:
        if not hasattr(store, "_connect"):
            return False
        from . import discussion_v36

        discussion_v36.setup(store)
        thread_id = str(payload.get("thread_id") or "").strip()[:128]
        raw_actor = str(payload.get("actor") or "").strip()
        if not thread_id or not raw_actor:
            return False
        local_nid = self._local_node_id.strip().lower()
        if "@" in raw_actor:
            actor, parsed_node = discussion_v36.parse_actor_spec(raw_actor, local_node_id=local_nid)
            raw_node = str(payload.get("node_id") or parsed_node).strip().lower()
        else:
            actor, _ = discussion_v36.parse_actor_spec(raw_actor, local_node_id=local_nid)
            raw_node = str(payload.get("node_id") or "").strip().lower()
        if raw_node == local_nid:
            eff_node = ""
        elif not raw_node and origin_node and origin_node != local_nid:
            eff_node = origin_node
        else:
            eff_node = raw_node

        invited_by = str(payload.get("invited_by") or f"owner@{origin_node}" if origin_node else "owner").strip()[:80]
        mode = str(payload.get("context_mode") or "summary_and_vault").strip()
        if mode not in discussion_v36.VALID_CONTEXT_MODES:
            mode = "summary_and_vault"
        joined_at = str(payload.get("joined_at") or timestamp()).strip()[:64] or timestamp()
        default_scope = store._default_sync_scope() if hasattr(store, "_default_sync_scope") else "demo"
        scope = str(payload.get("scope") or default_scope).strip()[:128] or default_scope
        thread_title = str(payload.get("thread_title") or "跨机同步讨论").strip()[:240] or "跨机同步讨论"

        inserted = False
        with closing(store._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if op_kind == "tombstone":
                conn.execute(
                    "DELETE FROM thread_participants WHERE thread_id=? AND actor=? AND node_id=?",
                    (thread_id, actor, eff_node),
                )
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO threads(id, title, scope, actor, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (thread_id, thread_title, scope, actor, joined_at, joined_at),
                )
                exists = conn.execute(
                    "SELECT 1 FROM thread_participants WHERE thread_id=? AND actor=? AND node_id=?",
                    (thread_id, actor, eff_node),
                ).fetchone()
                if exists is None:
                    conn.execute(
                        "INSERT INTO thread_participants("
                        "thread_id, actor, node_id, invited_by, context_mode, joined_at"
                        ") VALUES (?, ?, ?, ?, ?, ?)",
                        (thread_id, actor, eff_node, invited_by, mode, joined_at),
                    )
                    inserted = True
                else:
                    conn.execute(
                        "UPDATE thread_participants SET context_mode=? WHERE thread_id=? AND actor=? AND node_id=?",
                        (mode, thread_id, actor, eff_node),
                    )
        if inserted:
            self._publish_event(
                "thread.participant_added",
                {
                    "thread_id": thread_id,
                    "actor": actor,
                    "node_id": eff_node,
                    "invited_by": invited_by,
                    "context_mode": mode,
                    "origin_node_id": origin_node,
                    "from_sync": True,
                },
            )
        return True

    def _playback_project_memory_index(
        self,
        store: Any,
        op_record: dict[str, Any],
    ) -> bool:
        """Apply light `project_memory_index` metadata with `storage_state='remote_only'` & dual-file conflict coexistence."""
        if not hasattr(store, "_connect"):
            return False
        from . import handoff_ledger, vault

        handoff_ledger.setup(store)
        payload = op_record.get("payload") if isinstance(op_record.get("payload"), dict) else {}
        entity_id = str(op_record.get("entity_id") or "").strip()
        origin_node = str(op_record.get("origin_node_id") or "").strip().lower()
        op_kind = str(op_record.get("op_kind") or "upsert").strip().lower()
        is_hlc_conflict = bool(op_record.get("is_conflict"))

        meta = _sanitize_project_memory_index_payload(payload, entity_id=entity_id)
        doc_id = meta["id"] or entity_id or uid()
        default_scope = store._default_sync_scope() if hasattr(store, "_default_sync_scope") else "demo"
        scope = meta["scope"] or default_scope
        project = meta["project"] or "default"
        title = meta["title"] or meta["doc_key"] or "同步项目文档"
        doc_key = meta["doc_key"] or vault.derive_doc_key(title)
        version = max(1, int(meta["version"] or 1))
        summary = meta["summary"]
        kind = meta["kind"] or "doc"
        author = meta["author"] or getattr(store, "owner_id", "owner") or "owner"
        file_rel = meta["file_path"]
        mime_type = meta["mime_type"] or "text/markdown"
        sha = meta["sha256"]
        size_bytes = int(meta["size_bytes"] or 0)
        eff_origin = meta["origin_node_id"] or origin_node
        thread_id = meta["thread_id"]
        source_handoff_id = meta["source_handoff_id"]
        parent_sha256 = meta["parent_sha256"]
        tags = list(meta["tags"])
        now_iso = timestamp()
        created_at = meta["created_at"] or now_iso
        updated_at = meta["updated_at"] or now_iso

        store_state_dir = getattr(store, "state_dir", None) or self._state_dir
        local_blob_bytes: bytes | None = None
        if sha and store_state_dir is not None:
            try:
                vroot = vault.vault_root(store_state_dir)
                blob_rel = f"blobs/sha256/{sha[:2]}/{sha}"
                blob_path = vault.validate_safe_rel_path(vroot, blob_rel, allow_no_suffix=True)
                if blob_path.is_file() and not blob_path.is_symlink():
                    cand = vault._safe_read_bytes(vroot, blob_rel, allow_no_suffix=True)
                    if hashlib.sha256(cand).hexdigest() == sha:
                        local_blob_bytes = cand
            except Exception:
                local_blob_bytes = None
        storage_state = "local" if local_blob_bytes is not None else "remote_only"

        conflict_emitted: dict[str, Any] | None = None
        with closing(store._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_project_memory_storage_state_col(conn)

            if op_kind == "tombstone":
                conn.execute(
                    "UPDATE project_memory SET status='archived', updated_at=? WHERE id=?",
                    (updated_at, doc_id),
                )
                handoff_ledger.delete_project_memory_fts(conn, doc_id)
                return True

            # Idempotent dedup by identical content sha256 in the same (scope, project, doc_key).
            if sha:
                dup = conn.execute(
                    "SELECT id, storage_state FROM project_memory "
                    "WHERE scope=? AND project=? AND sha256=? AND status IN ('active', 'conflict_branch') LIMIT 1",
                    (scope, project, sha),
                ).fetchone()
                if dup is not None:
                    if storage_state == "local" and str(dup["storage_state"] or "") != "local":
                        conn.execute(
                            "UPDATE project_memory SET storage_state='local', updated_at=? WHERE id=?",
                            (updated_at, dup["id"]),
                        )
                    return True

            active_rows = (
                conn.execute(
                    "SELECT * FROM project_memory "
                    "WHERE scope=? AND project=? AND doc_key=? AND status='active' "
                    "ORDER BY version DESC, updated_at DESC",
                    (scope, project, doc_key),
                ).fetchall()
                if doc_key
                else []
            )

            # Detect offline concurrent edits on the same doc_key (never overwrite or lose data!).
            is_concurrent_doc_conflict = False
            primary_row = active_rows[0] if active_rows else None
            if primary_row is not None:
                cur_sha = str(primary_row["sha256"] or "").lower()
                cur_ver = int(primary_row["version"] or 1)
                is_parent_linked = bool(parent_sha256 and cur_sha and parent_sha256 == cur_sha)
                if cur_sha and sha and cur_sha != sha:
                    if (
                        is_hlc_conflict
                        or (version <= cur_ver and not is_parent_linked)
                        or (bool(parent_sha256) and parent_sha256 != cur_sha)
                    ):
                        is_concurrent_doc_conflict = True
                elif is_hlc_conflict and (not sha or cur_sha != sha):
                    is_concurrent_doc_conflict = True

            eff_source_handoff_id = None
            if source_handoff_id:
                if conn.execute("SELECT 1 FROM structured_handoffs WHERE id=?", (source_handoff_id,)).fetchone() is not None:
                    eff_source_handoff_id = source_handoff_id

            if is_concurrent_doc_conflict and primary_row is not None:
                # Dual-file coexistence (`v2-<h8>.md`) + secondary branch status='conflict_branch'!
                conflict_ver = max(version, int(primary_row["version"] or 1))
                conflict_file_rel = _build_conflict_branch_file_path(
                    file_rel or str(primary_row["file_path"] or ""),
                    doc_key=doc_key,
                    version=conflict_ver,
                    sha256=sha,
                    kind=kind,
                    date_prefix=created_at[:10],
                )
                branch_id = doc_id
                if conn.execute("SELECT 1 FROM project_memory WHERE id=?", (branch_id,)).fetchone() is not None:
                    h8 = sha[:8] if sha else uuid.uuid4().hex[:8]
                    branch_id = f"{doc_id[:96]}-cb-{h8}"

                if local_blob_bytes is not None and store_state_dir is not None:
                    try:
                        vroot = vault.ensure_vault_dirs(store_state_dir)
                        vault._safe_write_bytes(vroot, conflict_file_rel, local_blob_bytes, allow_no_suffix=False)
                    except Exception:
                        pass

                conn.execute(
                    """
                    INSERT INTO project_memory(
                        id, scope, project, source_handoff_id, author, kind, summary, ref, created_at,
                        doc_key, version, title, tags_json, file_path, mime_type, sha256, size_bytes,
                        origin_node_id, thread_id, superseded_by, status, updated_at, storage_state
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'conflict_branch', ?, ?)
                    """,
                    (
                        branch_id,
                        scope,
                        project,
                        eff_source_handoff_id,
                        author,
                        kind,
                        summary,
                        conflict_file_rel,
                        created_at,
                        doc_key,
                        conflict_ver,
                        title,
                        as_json(tags),
                        conflict_file_rel,
                        mime_type,
                        sha,
                        size_bytes,
                        eff_origin,
                        thread_id,
                        updated_at,
                        storage_state,
                    ),
                )
                handoff_ledger.upsert_project_memory_fts(
                    conn,
                    memory_id=branch_id,
                    scope=scope,
                    project=project,
                    title=title,
                    summary=summary,
                    tags=tags,
                    kind=kind,
                )
                conflict_emitted = {
                    "doc_key": doc_key,
                    "scope": scope,
                    "project": project,
                    "primary_id": str(primary_row["id"]),
                    "primary_file_path": str(primary_row["file_path"] or ""),
                    "conflict_branch_id": branch_id,
                    "conflict_file_path": conflict_file_rel,
                    "sha256": sha,
                    "origin_node_id": eff_origin,
                }
            else:
                eff_status = meta["status"] if meta["status"] in {"active", "superseded", "archived", "conflict_branch"} else "active"
                eff_file_rel = file_rel
                if not eff_file_rel and doc_key:
                    subdir = vault._subdir_for_kind(kind)
                    slug = vault.safe_slug(doc_key, fallback=(sha[:12] if sha else "doc"))
                    date_pfx = re.sub(r"[^0-9-]", "", created_at[:10]) or now_iso[:10]
                    fn = vault.validate_filename(
                        f"{date_pfx}-{slug}.md" if version <= 1 else f"{date_pfx}-{slug}-v{version}.md"
                    )
                    eff_file_rel = f"{subdir}/{fn}"

                if local_blob_bytes is not None and eff_file_rel and store_state_dir is not None:
                    try:
                        vroot = vault.ensure_vault_dirs(store_state_dir)
                        target_f = vault.validate_safe_rel_path(vroot, eff_file_rel, allow_no_suffix=False)
                        if not target_f.exists():
                            vault._safe_write_bytes(vroot, eff_file_rel, local_blob_bytes, allow_no_suffix=False)
                    except Exception:
                        pass

                conn.execute(
                    """
                    INSERT INTO project_memory(
                        id, scope, project, source_handoff_id, author, kind, summary, ref, created_at,
                        doc_key, version, title, tags_json, file_path, mime_type, sha256, size_bytes,
                        origin_node_id, thread_id, superseded_by, status, updated_at, storage_state
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        summary=excluded.summary,
                        title=excluded.title,
                        tags_json=excluded.tags_json,
                        file_path=CASE WHEN excluded.file_path<>'' THEN excluded.file_path ELSE project_memory.file_path END,
                        sha256=CASE WHEN excluded.sha256<>'' THEN excluded.sha256 ELSE project_memory.sha256 END,
                        size_bytes=CASE WHEN excluded.size_bytes>0 THEN excluded.size_bytes ELSE project_memory.size_bytes END,
                        version=MAX(project_memory.version, excluded.version),
                        status=excluded.status,
                        updated_at=excluded.updated_at,
                        storage_state=CASE WHEN project_memory.storage_state='local' OR excluded.storage_state='local'
                            THEN 'local' ELSE 'remote_only' END
                    """,
                    (
                        doc_id,
                        scope,
                        project,
                        eff_source_handoff_id,
                        author,
                        kind,
                        summary,
                        meta["ref"] or eff_file_rel,
                        created_at,
                        doc_key,
                        version,
                        title,
                        as_json(tags),
                        eff_file_rel,
                        mime_type,
                        sha,
                        size_bytes,
                        eff_origin,
                        thread_id,
                        meta["superseded_by"],
                        eff_status,
                        updated_at,
                        storage_state,
                    ),
                )
                if eff_status == "active":
                    for prev in active_rows:
                        if str(prev["id"]) != doc_id:
                            conn.execute(
                                "UPDATE project_memory SET status='superseded', superseded_by=?, updated_at=? WHERE id=?",
                                (doc_id, updated_at, prev["id"]),
                            )
                            handoff_ledger.delete_project_memory_fts(conn, prev["id"])
                    handoff_ledger.upsert_project_memory_fts(
                        conn,
                        memory_id=doc_id,
                        scope=scope,
                        project=project,
                        title=title,
                        summary=summary,
                        tags=tags,
                        kind=kind,
                    )

        if conflict_emitted is not None:
            self._publish_event("sync.conflict", {"entity_type": "project_memory_index", **conflict_emitted})
        return True

    def _playback_handoff_meta(
        self,
        store: Any,
        payload: dict[str, Any],
        origin_node: str,
        op_kind: str,
    ) -> bool:
        """Apply light `handoff_meta` op idempotently into `structured_handoffs`."""
        if not hasattr(store, "_connect"):
            return False
        from . import handoff_ledger

        handoff_ledger.setup(store)
        meta = _sanitize_handoff_meta_payload(payload)
        hid = meta["id"] or uid()
        thread_id = meta["thread_id"] or f"thr-handoff-{hid[:12]}"
        default_scope = store._default_sync_scope() if hasattr(store, "_default_sync_scope") else "demo"
        scope = meta["scope"] or default_scope
        project = meta["project"] or "default"
        owner_fallback = getattr(store, "owner_id", "owner") or "owner"
        from_actor = meta["from_actor"] or owner_fallback
        to_actor = meta["to_actor"] or owner_fallback
        coordinator_actor = str(meta.get("coordinator_actor") or "").strip()[:128] or None
        goal = meta["goal"] or "跨机交接单"
        branch = str(meta.get("branch") or "").strip()[:120]
        commit_ref = str(meta.get("commit_ref") or "").strip()[:120]
        storage_scope = meta["storage_scope"]
        status = meta["status"]
        if status not in {"open", "taken", "completed", "handed_back", "blocked", "cancelled"}:
            status = "open"
        if op_kind == "tombstone":
            status = "cancelled"
        archived = 1 if (bool(meta.get("archived")) or op_kind == "tombstone") else 0
        now_iso = timestamp()
        created_at = str(meta.get("created_at") or now_iso).strip()[:64] or now_iso
        updated_at = str(meta.get("updated_at") or now_iso).strip()[:64] or now_iso
        taken_at = str(meta.get("taken_at") or "").strip()[:64] or None
        finished_at = str(meta.get("finished_at") or "").strip()[:64] or None

        gave_obj = meta.get("gave") if isinstance(meta.get("gave"), list) else []
        withheld_obj = meta.get("withheld") if isinstance(meta.get("withheld"), list) else []
        next_steps_obj = meta.get("next_steps") if isinstance(meta.get("next_steps"), list) else []
        receipt_obj = meta.get("receipt") if isinstance(meta.get("receipt"), dict) else None
        req_key = f"sync:{origin_node or 'remote'}:{hid}"[:160]

        with closing(store._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR IGNORE INTO threads(id, title, scope, actor, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (thread_id, f"[{project}] {goal[:180]}", scope, from_actor, created_at, updated_at),
            )
            conn.execute(
                """
                INSERT INTO structured_handoffs(
                    id, thread_id, scope, project, from_actor, to_actor, coordinator_actor,
                    goal, branch, commit_ref, gave_json, withheld_json, next_steps_json,
                    storage_scope, status, lease, lease_until, archived, receipt_json,
                    request_key, created_at, updated_at, taken_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    goal=CASE WHEN excluded.goal<>'' THEN excluded.goal ELSE structured_handoffs.goal END,
                    branch=CASE WHEN excluded.branch<>'' THEN excluded.branch ELSE structured_handoffs.branch END,
                    commit_ref=CASE WHEN excluded.commit_ref<>'' THEN excluded.commit_ref ELSE structured_handoffs.commit_ref END,
                    status=excluded.status,
                    archived=excluded.archived,
                    receipt_json=COALESCE(excluded.receipt_json, structured_handoffs.receipt_json),
                    updated_at=CASE WHEN excluded.updated_at > structured_handoffs.updated_at
                        THEN excluded.updated_at ELSE structured_handoffs.updated_at END,
                    taken_at=COALESCE(excluded.taken_at, structured_handoffs.taken_at),
                    finished_at=COALESCE(excluded.finished_at, structured_handoffs.finished_at)
                """,
                (
                    hid,
                    thread_id,
                    scope,
                    project,
                    from_actor,
                    to_actor,
                    coordinator_actor,
                    goal,
                    branch,
                    commit_ref,
                    as_json(gave_obj),
                    as_json(withheld_obj),
                    as_json(next_steps_obj),
                    storage_scope,
                    status,
                    archived,
                    as_json(receipt_obj) if receipt_obj is not None else None,
                    req_key,
                    created_at,
                    updated_at,
                    taken_at,
                    finished_at,
                ),
            )
        self._publish_event(
            "handoff.synced",
            {
                "handoff_id": hid,
                "thread_id": thread_id,
                "project": project,
                "status": status,
                "origin_node_id": origin_node,
            },
        )
        return True

    def _playback_remote_op(self, op_record: dict[str, Any]) -> bool:
        """Apply a winning synced op to real local business stores (`Store` / Saber SQLite) with anti-loop safety."""
        sync_domain = str(op_record.get("sync_domain") or "").strip().lower()
        entity_type = str(op_record.get("entity_type") or "").strip().lower()
        entity_id = str(op_record.get("entity_id") or "").strip()
        origin_node = str(op_record.get("origin_node_id") or "").strip().lower()
        room_id = str(op_record.get("room_id") or "").strip()
        op_kind = str(op_record.get("op_kind") or "upsert").strip().lower()
        payload = op_record.get("payload") if isinstance(op_record.get("payload"), dict) else {}

        if sync_domain in {DOMAIN_OWNER_THREAD, DOMAIN_SHARED_ROOM}:
            store = self._resolve_store()
            if store is None:
                return False
            try:
                if entity_type in THREAD_ENTITY_TYPES and hasattr(store, "apply_synced_thread"):
                    t_payload = dict(payload)
                    t_payload.setdefault("id", entity_id)
                    t_payload.setdefault("thread_id", entity_id)
                    t_payload.setdefault("sync_domain", sync_domain)
                    t_payload.setdefault("op_kind", op_kind)
                    if room_id:
                        t_payload.setdefault("room_id", room_id)
                    store.apply_synced_thread(t_payload, origin_node)
                    return True
                if entity_type in MESSAGE_ENTITY_TYPES and hasattr(store, "apply_synced_message"):
                    m_payload = dict(payload)
                    m_payload.setdefault("id", entity_id)
                    m_payload.setdefault("message_id", entity_id)
                    if "text" not in m_payload and "body" in m_payload:
                        m_payload["text"] = m_payload["body"]
                    elif "body" not in m_payload and "text" in m_payload:
                        m_payload["body"] = m_payload["text"]
                    m_payload.setdefault("sync_domain", sync_domain)
                    m_payload.setdefault("op_kind", op_kind)
                    if room_id:
                        m_payload.setdefault("room_id", room_id)
                    store.apply_synced_message(m_payload, origin_node)
                    return True
                if entity_type in THREAD_PARTICIPANT_ENTITY_TYPES:
                    return self._playback_thread_participant(store, payload, origin_node, op_kind)
                if entity_type in PROJECT_MEMORY_INDEX_ENTITY_TYPES:
                    return self._playback_project_memory_index(store, op_record)
                if entity_type in HANDOFF_META_ENTITY_TYPES:
                    h_payload = dict(payload)
                    h_payload.setdefault("id", entity_id)
                    return self._playback_handoff_meta(store, h_payload, origin_node, op_kind)
            except Exception:
                return False
            return False

        if sync_domain in {DOMAIN_SABER_CORE, DOMAIN_SABER_MEMORY}:
            if sync_domain == DOMAIN_SABER_CORE:
                block_key = str(payload.get("block_key") or entity_id).strip().lower()
                if entity_id.lower() in EXCLUDED_CORE_BLOCKS or block_key in EXCLUDED_CORE_BLOCKS:
                    return False
            if callable(self.saber_apply_callback):
                try:
                    self.saber_apply_callback(dict(op_record))
                    return True
                except Exception:
                    return False
            try:
                from saber_agent.memory_sync_bridge import apply_remote_sync_op

                res = apply_remote_sync_op(self._state_dir, dict(op_record))
                return bool(isinstance(res, dict) and res.get("ok", True))
            except ImportError:
                # Pre-merge fallback if saber.sqlite already exists locally.
                saber_db = self._state_dir / "saber.sqlite"
                if saber_db.is_file():
                    try:
                        from saber_agent.core_memory import CoreMemoryStore

                        mem_store = CoreMemoryStore(saber_db)
                        mapped_et = "core_block" if entity_type in SABER_CORE_ENTITY_TYPES else "memory"
                        mapped_op = {
                            **op_record,
                            "entity_type": mapped_et,
                            "op_type": "delete" if op_kind == "tombstone" else op_kind,
                        }
                        res = mem_store.apply_remote_memory_op(
                            mapped_op,
                            caller_tier=str(op_record.get("caller_tier") or "owner_self"),
                            source_node_id=origin_node,
                        )
                        return bool(isinstance(res, dict) and res.get("ok"))
                    except Exception:
                        return False
                return False
            except Exception:
                return False
        return False

    # ------------------------------------------------------------------
    # Frozen Public API #6: handle_inbound_envelope (sync_push / sync_pull / sync_ack)
    # ------------------------------------------------------------------

    def _check_storage_quota_locked(self, conn: sqlite3.Connection, *, peer_node_id: str) -> tuple[bool, str]:
        """Enforce database size and op-log row ceilings against storage amplification DoS."""
        try:
            if self.db_path.is_file() and self.db_path.stat().st_size > MAX_SYNC_DB_BYTES:
                return False, "storage_quota_exceeded"
        except OSError:
            pass
        row = conn.execute("SELECT COUNT(*) AS cnt FROM sync_op_log").fetchone()
        if row is not None and int(row["cnt"] or 0) >= MAX_OP_LOG_ROWS:
            return False, "op_log_quota_exceeded"
        return True, ""

    def _apply_single_remote_op(
        self,
        conn: sqlite3.Connection,
        *,
        op: dict[str, Any],
        peer_node_id: str,
        trust_tier: str,
        sync_domain: str,
        room_id: str,
        playback_sink: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str]:
        """Apply one inbound op inside an active BEGIN IMMEDIATE transaction.

        Enforces NEW-P0-01 (domain/room isolation + composite PK + charter_notes/node_identity exclusion)
        and NEW-P0-02 (origin_node_id anti-spoofing + per-op room_type ACL + conflict quota).
        Returns `(outcome, detail)` where outcome in {'applied', 'duplicate', 'conflict', 'rejected'}.
        """
        op_id = str(op.get("op_id") or "").strip()
        remote_hlc = str(op.get("hlc") or "").strip()
        claimed_origin = str(op.get("origin_node_id") or "").strip().lower()
        entity_type = str(op.get("entity_type") or "").strip().lower()
        entity_id = str(op.get("entity_id") or "").strip()
        op_kind = str(op.get("op_kind") or op.get("op_type") or "upsert").strip().lower()
        parent_hlc = str(op.get("parent_hlc") or "").strip()
        raw_payload = op.get("payload")
        eff_room = room_id if sync_domain == DOMAIN_SHARED_ROOM else ""

        if not op_id or not remote_hlc or not entity_type or not entity_id:
            return "rejected", "missing_required_fields"
        if op_kind not in VALID_OP_KINDS:
            return "rejected", "invalid_op_kind"
        if not isinstance(raw_payload, dict):
            return "rejected", "invalid_payload"

        # NEW-P0-02: Never trust spoofed local origin_node_id; bind external_peer origin to authenticated peer_node_id.
        if claimed_origin and claimed_origin == self._local_node_id:
            return "rejected", "spoofed_local_origin_node_id"
        if trust_tier != "owner_self":
            if claimed_origin and claimed_origin != peer_node_id:
                return "rejected", "spoofed_external_origin_node_id"
            origin_node = peer_node_id
        else:
            origin_node = claimed_origin or peer_node_id

        # Hard exclude node_identity & charter_notes (including payload.block_key spoofing).
        if sync_domain == DOMAIN_SABER_CORE:
            eid_low = entity_id.lower()
            bkey_low = str(raw_payload.get("block_key") or "").strip().lower()
            if eid_low == "node_identity" or bkey_low == "node_identity":
                return "rejected", "node_identity_excluded"
            if eid_low == "charter_notes" or bkey_low == "charter_notes":
                return "rejected", "charter_notes_excluded"

        # NEW-P0-01: Strict entity_type <-> sync_domain consistency.
        if entity_type in SABER_CORE_ENTITY_TYPES and sync_domain != DOMAIN_SABER_CORE:
            return "rejected", "domain_entity_mismatch"
        if entity_type in SABER_MEMORY_ENTITY_TYPES and sync_domain != DOMAIN_SABER_MEMORY:
            return "rejected", "domain_entity_mismatch"
        if sync_domain == DOMAIN_SABER_CORE and entity_type not in SABER_CORE_ENTITY_TYPES:
            return "rejected", "domain_entity_mismatch"
        if sync_domain == DOMAIN_SABER_MEMORY and entity_type not in SABER_MEMORY_ENTITY_TYPES:
            return "rejected", "domain_entity_mismatch"
        if sync_domain == DOMAIN_SHARED_ROOM:
            if not eff_room:
                return "rejected", "missing_room_id"
            if entity_type not in SHARED_ROOM_ALLOWED_ENTITY_TYPES:
                return "rejected", "domain_entity_mismatch"
            if trust_tier != "owner_self":
                # Verify room_type-scoped ACL for this specific entity_type (prevents cross-room_type escalation).
                req_rtype = _infer_room_type(entity_type, str(op.get("room_type") or ""))
                if req_rtype is not None:
                    acl_mode = self._get_active_room_acl(conn, peer_node_id, eff_room, room_type=req_rtype)
                    if acl_mode != "read_write":
                        return "rejected", "room_acl_type_denied" if acl_mode is None else "room_acl_read_only"
                # Hard isolation: external_peer MUST NEVER shadow, overwrite, or soft-delete an entity
                # already owned in any owner-private domain or another room!
                cross_hit = conn.execute(
                    """
                    SELECT sync_domain, room_id FROM sync_entity_versions
                    WHERE entity_type=? AND entity_id=?
                      AND (sync_domain IN ('owner_thread', 'saber_core', 'saber_memory')
                           OR (sync_domain='shared_room' AND room_id<>?))
                    LIMIT 1
                    """,
                    (entity_type, entity_id, eff_room),
                ).fetchone()
                if cross_hit is not None:
                    return "rejected", "cross_domain_entity_denied"

        # External peer secondary privacy check on inbound data too
        payload = raw_payload
        if trust_tier != "owner_self":
            payload, _ = sanitize_payload_for_external(raw_payload)

        # Idempotent deduplication via sync_applied_ops
        already = conn.execute("SELECT 1 FROM sync_applied_ops WHERE op_id=?", (op_id,)).fetchone()
        if already is not None:
            return "duplicate", "already_applied"

        # Merge HLC with strict 60s future-drift poisoning guard
        try:
            _, pt, lc = self.clock.receive(remote_hlc)
        except ClockSkewError as exc:
            self._publish_event(
                "sync.clock_skew_warning",
                {"peer_node_id": peer_node_id, "op_id": op_id, "remote_hlc": remote_hlc, "detail": str(exc)},
            )
            return "rejected", "clock_skew_exceeded"
        except SyncError:
            return "rejected", "invalid_hlc"
        self._persist_clock_locked(conn, pt, lc)

        # Verify expected_sha on wire payload for owner_self before light-index normalization.
        expected_sha = str(op.get("payload_sha256") or "").strip().lower()
        if trust_tier == "owner_self" and expected_sha:
            raw_wire_sha = _sha256_text(_canonical_json(raw_payload))
            if expected_sha != raw_wire_sha:
                return "rejected", "payload_sha256_mismatch"

        # Enforce light-index payload bounds so large file bodies NEVER enter sync_op_log / sync_entity_versions.
        if entity_type in PROJECT_MEMORY_INDEX_ENTITY_TYPES:
            try:
                payload = _sanitize_project_memory_index_payload(payload, entity_id=entity_id)
            except Fault:
                return "rejected", "project_memory_index_too_large"
        elif entity_type in HANDOFF_META_ENTITY_TYPES:
            try:
                payload = _sanitize_handoff_meta_payload(payload, entity_id=entity_id)
            except Fault:
                return "rejected", "handoff_meta_too_large"

        payload_json = _canonical_json(payload)
        payload_sha = _sha256_text(payload_json)

        now_iso = timestamp()
        # Lookup strictly scoped to composite primary key (sync_domain, room_id, entity_type, entity_id)!
        existing = conn.execute(
            """
            SELECT * FROM sync_entity_versions
            WHERE sync_domain=? AND room_id=? AND entity_type=? AND entity_id=?
            """,
            (sync_domain, eff_room, entity_type, entity_id),
        ).fetchone()
        is_deleted = 1 if op_kind == "tombstone" else 0

        # Check conflict quota BEFORE committing writes if this op will create a new open conflict.
        is_concurrent_conflict = False
        remote_wins = True
        if existing is not None:
            if str(existing["sync_domain"]) != sync_domain or str(existing["room_id"]) != eff_room:
                return "rejected", "cross_domain_entity_denied"
            local_hlc = str(existing["current_hlc"])
            local_sha = str(existing["payload_sha256"] or "")
            is_append_only = entity_type in APPEND_ONLY_ENTITY_TYPES and op_kind == "insert"
            is_concurrent_conflict = (
                (not is_append_only)
                and parent_hlc != local_hlc
                and remote_hlc != local_hlc
                and payload_sha != local_sha
            )
            remote_wins = remote_hlc > local_hlc
            if is_concurrent_conflict:
                total_open = int(
                    (conn.execute("SELECT COUNT(*) AS cnt FROM sync_conflicts WHERE status='open'").fetchone() or {"cnt": 0})["cnt"]
                )
                if total_open >= MAX_OPEN_CONFLICTS:
                    return "rejected", "conflict_quota_exceeded"
                if trust_tier != "owner_self":
                    peer_open = int(
                        (
                            conn.execute(
                                """
                                SELECT COUNT(*) AS cnt FROM sync_conflicts
                                WHERE status='open' AND (winner_node_id=? OR loser_node_id=?)
                                """,
                                (peer_node_id, peer_node_id),
                            ).fetchone()
                            or {"cnt": 0}
                        )["cnt"]
                    )
                    if peer_open >= MAX_OPEN_CONFLICTS_PER_PEER:
                        return "rejected", "peer_conflict_quota_exceeded"

        # Record into sync_applied_ops & sync_op_log (preserving validated origin_node_id for anti-echo!)
        conn.execute(
            """
            INSERT INTO sync_applied_ops(op_id, origin_node_id, hlc, sync_domain, applied_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (op_id, origin_node, remote_hlc, sync_domain, now_iso),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO sync_op_log(
                op_id, hlc, origin_node_id, sync_domain, room_id,
                entity_type, entity_id, op_kind, parent_hlc,
                payload_json, payload_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                op_id,
                remote_hlc,
                origin_node,
                sync_domain,
                eff_room,
                entity_type,
                entity_id,
                op_kind,
                parent_hlc,
                payload_json,
                payload_sha,
                now_iso,
            ),
        )

        playback_item = {
            "op_id": op_id,
            "hlc": remote_hlc,
            "origin_node_id": origin_node,
            "sync_domain": sync_domain,
            "room_id": eff_room,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "op_kind": op_kind,
            "op_type": op_kind,
            "payload": payload,
            "caller_tier": trust_tier,
            "source_node_id": origin_node,
        }

        if existing is None:
            conn.execute(
                """
                INSERT INTO sync_entity_versions(
                    sync_domain, room_id, entity_type, entity_id, field_name,
                    current_hlc, origin_node_id, last_op_id, payload_json, payload_sha256,
                    deleted, deleted_at, updated_at
                ) VALUES (?, ?, ?, ?, '*', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sync_domain,
                    eff_room,
                    entity_type,
                    entity_id,
                    remote_hlc,
                    origin_node,
                    op_id,
                    payload_json,
                    payload_sha,
                    is_deleted,
                    now_iso if is_deleted else "",
                    now_iso,
                ),
            )
            if playback_sink is not None:
                playback_sink.append(playback_item)
            return "applied", "inserted"

        local_hlc = str(existing["current_hlc"])
        local_json = str(existing["payload_json"] or "{}")
        local_op_id = str(existing["last_op_id"] or "")
        local_origin = str(existing["origin_node_id"] or self._local_node_id)

        if is_concurrent_conflict and entity_type in PROJECT_MEMORY_INDEX_ENTITY_TYPES:
            playback_item["is_conflict"] = True
            playback_item["remote_wins"] = bool(remote_wins)

        if remote_wins:
            conn.execute(
                """
                UPDATE sync_entity_versions
                SET current_hlc=?, origin_node_id=?, last_op_id=?, payload_json=?, payload_sha256=?,
                    deleted=?, deleted_at=?, updated_at=?
                WHERE sync_domain=? AND room_id=? AND entity_type=? AND entity_id=?
                """,
                (
                    remote_hlc,
                    origin_node,
                    op_id,
                    payload_json,
                    payload_sha,
                    is_deleted,
                    now_iso if is_deleted else "",
                    now_iso,
                    sync_domain,
                    eff_room,
                    entity_type,
                    entity_id,
                ),
            )
            if playback_sink is not None:
                playback_sink.append(playback_item)
        elif is_concurrent_conflict and entity_type in PROJECT_MEMORY_INDEX_ENTITY_TYPES and playback_sink is not None:
            # Always materialize dual-file coexistence (`v<ver>-<h8>.md` + `status='conflict_branch'`) even if remote HLC lost tie-break.
            playback_sink.append(playback_item)

        if is_concurrent_conflict:
            conflict_id = f"conf-{uuid.uuid4().hex[:16]}"
            if remote_wins:
                w_op, w_hlc, w_node, w_json = op_id, remote_hlc, origin_node, payload_json
                l_op, l_hlc, l_node, l_json = local_op_id, local_hlc, local_origin, local_json
            else:
                w_op, w_hlc, w_node, w_json = local_op_id, local_hlc, local_origin, local_json
                l_op, l_hlc, l_node, l_json = op_id, remote_hlc, origin_node, payload_json
            conn.execute(
                """
                INSERT INTO sync_conflicts(
                    conflict_id, sync_domain, room_id, entity_type, entity_id, field_name,
                    winner_op_id, winner_hlc, winner_node_id, winner_snapshot_json,
                    loser_op_id, loser_hlc, loser_node_id, loser_snapshot_json,
                    status, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, '*', ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, '')
                """,
                (
                    conflict_id,
                    sync_domain,
                    eff_room,
                    entity_type,
                    entity_id,
                    w_op,
                    w_hlc,
                    w_node,
                    w_json,
                    l_op,
                    l_hlc,
                    l_node,
                    l_json,
                    now_iso,
                ),
            )
            self._publish_event(
                "sync.conflict",
                {
                    "conflict_id": conflict_id,
                    "sync_domain": sync_domain,
                    "entity_type": entity_type,
                    "entity_id": entity_id,
                    "winner_node_id": w_node,
                    "loser_node_id": l_node,
                },
            )
            return "conflict", conflict_id

        return ("applied", "updated") if remote_wins else ("applied", "stale_lww_kept_local")

    # ------------------------------------------------------------------
    # Legacy Thread On-Demand Pull Waiters & Responder (Decision 5)
    # ------------------------------------------------------------------

    def _register_legacy_waiter(self, req_id: str) -> tuple[threading.Event, dict[str, Any]]:
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._legacy_waiters_lock:
            self._legacy_waiters[req_id] = (ev, box)
        return ev, box

    def _pop_legacy_waiter(self, req_id: str) -> None:
        with self._legacy_waiters_lock:
            self._legacy_waiters.pop(req_id, None)

    def _resolve_legacy_waiter(self, req_id: str, envelope: dict[str, Any]) -> bool:
        clean_id = str(req_id or "").strip()
        if not clean_id:
            return False
        with self._legacy_waiters_lock:
            entry = self._legacy_waiters.get(clean_id)
        if entry is None:
            return False
        ev, box = entry
        box["envelope"] = dict(envelope)
        ev.set()
        return True

    def _handle_legacy_thread_pull(
        self,
        envelope: dict[str, Any],
        *,
        peer_node_id: str,
        trust_tier: str,
    ) -> dict[str, Any]:
        """Respond to an on-demand `mode='legacy_thread'` `sync_pull` for ONE specific thread without touching `sync_op_log`."""
        req_id = str(envelope.get("req_id") or "").strip()
        remote_thread_id = str(envelope.get("thread_id") or envelope.get("remote_thread_id") or "").strip()
        try:
            message_offset = max(0, int(envelope.get("message_offset") or 0))
        except (TypeError, ValueError):
            message_offset = 0
        try:
            max_messages = max(1, min(int(envelope.get("max_messages") or DEFAULT_MAX_BATCH_OPS), MAX_OPS_PER_BATCH))
        except (TypeError, ValueError):
            max_messages = DEFAULT_MAX_BATCH_OPS
        try:
            max_bytes = max(4096, min(int(envelope.get("max_bytes") or MAX_SYNC_BATCH_BYTES), MAX_SYNC_BATCH_BYTES))
        except (TypeError, ValueError):
            max_bytes = MAX_SYNC_BATCH_BYTES

        with closing(self._connect()) as conn:
            allowed, err_code, req_kind = self._authorize_peer_domain(
                conn,
                peer_node_id=peer_node_id,
                trust_tier=trust_tier,
                sync_domain=DOMAIN_OWNER_THREAD,
                room_id="",
                write_intent=False,
            )
            if not allowed:
                err_text = f"拒绝节点 {peer_node_id}（{trust_tier}）按需拉取历史旧帖：{err_code}"
                return {
                    "ok": False,
                    "policy_denied": True,
                    "error_code": err_code,
                    "required_kind": req_kind,
                    "error": err_text,
                    "reply_envelope": {
                        "type": "sync_ack",
                        "sync_proto": SYNC_PROTO_VERSION,
                        "mode": "legacy_thread",
                        "batch_id": req_id,
                        "in_reply_to": req_id,
                        "sync_domain": DOMAIN_OWNER_THREAD,
                        "room_id": "",
                        "thread_id": remote_thread_id,
                        "acked_seq": 0,
                        "policy_denied": True,
                        "error_code": err_code,
                        "required_kind": req_kind,
                        "error": err_text,
                    },
                }

        if not remote_thread_id or len(remote_thread_id) > 128:
            err_text = "缺少合法的目标旧帖 thread_id"
            return {
                "ok": False,
                "error_code": "invalid_thread_id",
                "error": err_text,
                "reply_envelope": {
                    "type": "sync_ack",
                    "sync_proto": SYNC_PROTO_VERSION,
                    "mode": "legacy_thread",
                    "batch_id": req_id,
                    "in_reply_to": req_id,
                    "sync_domain": DOMAIN_OWNER_THREAD,
                    "room_id": "",
                    "thread_id": remote_thread_id,
                    "acked_seq": 0,
                    "error_code": "invalid_thread_id",
                    "error": err_text,
                },
            }

        store = self._resolve_store()
        if store is None or not hasattr(store, "_connect"):
            err_text = "本机 Store 未就绪，无法提供历史旧帖拉取"
            return {
                "ok": False,
                "error_code": "store_unavailable",
                "error": err_text,
                "reply_envelope": {
                    "type": "sync_ack",
                    "sync_proto": SYNC_PROTO_VERSION,
                    "mode": "legacy_thread",
                    "batch_id": req_id,
                    "in_reply_to": req_id,
                    "sync_domain": DOMAIN_OWNER_THREAD,
                    "room_id": "",
                    "thread_id": remote_thread_id,
                    "acked_seq": 0,
                    "error_code": "store_unavailable",
                    "error": err_text,
                },
            }

        with closing(store._connect()) as sconn:
            trow = sconn.execute(
                "SELECT * FROM threads WHERE id=?",
                (remote_thread_id,),
            ).fetchone()
            if trow is None:
                err_text = f"找不到历史旧帖：{remote_thread_id}"
                return {
                    "ok": False,
                    "error_code": "thread_not_found",
                    "error": err_text,
                    "reply_envelope": {
                        "type": "sync_ack",
                        "sync_proto": SYNC_PROTO_VERSION,
                        "mode": "legacy_thread",
                        "batch_id": req_id,
                        "in_reply_to": req_id,
                        "sync_domain": DOMAIN_OWNER_THREAD,
                        "room_id": "",
                        "thread_id": remote_thread_id,
                        "acked_seq": 0,
                        "error_code": "thread_not_found",
                        "error": err_text,
                    },
                }

            tdict = dict(trow)
            cnt_row = sconn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE thread_id=?",
                (remote_thread_id,),
            ).fetchone()
            total_messages = int(cnt_row["cnt"] or 0) if cnt_row is not None else 0

            msg_rows = sconn.execute(
                "SELECT * FROM messages WHERE thread_id=? ORDER BY at ASC, id ASC LIMIT ? OFFSET ?",
                (remote_thread_id, max_messages, message_offset),
            ).fetchall()

            participant_rows: list[dict[str, Any]] = []
            if message_offset == 0:
                has_tp = sconn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_participants'"
                ).fetchone()
                if has_tp is not None:
                    prows = sconn.execute(
                        "SELECT thread_id, actor, node_id, invited_by, context_mode, joined_at "
                        "FROM thread_participants WHERE thread_id=? ORDER BY joined_at ASC, actor ASC LIMIT 128",
                        (remote_thread_id,),
                    ).fetchall()
                    participant_rows = [dict(r) for r in prows]

        header_ops: list[dict[str, Any]] = []
        if message_offset == 0:
            header_ops.append(
                {
                    "entity_type": "thread",
                    "entity_id": remote_thread_id,
                    "origin_node_id": self._local_node_id,
                    "op_kind": "upsert",
                    "payload": {
                        "id": remote_thread_id,
                        "thread_id": remote_thread_id,
                        "title": str(tdict.get("title") or ""),
                        "scope": str(tdict.get("scope") or ""),
                        "actor": str(tdict.get("actor") or ""),
                        "created_at": str(tdict.get("created_at") or ""),
                        "updated_at": str(tdict.get("updated_at") or ""),
                        "max_agent_hops": tdict.get("max_agent_hops"),
                    },
                }
            )
            for pdict in participant_rows:
                p_actor = str(pdict.get("actor") or "").strip()
                p_node = str(pdict.get("node_id") or "").strip().lower()
                if not p_actor:
                    continue
                header_ops.append(
                    {
                        "entity_type": "thread_participant",
                        "entity_id": f"{remote_thread_id}:{p_actor}@{p_node}" if p_node else f"{remote_thread_id}:{p_actor}",
                        "origin_node_id": self._local_node_id,
                        "op_kind": "upsert",
                        "payload": {
                            "thread_id": remote_thread_id,
                            "actor": p_actor,
                            "node_id": p_node,
                            "invited_by": str(pdict.get("invited_by") or ""),
                            "context_mode": str(pdict.get("context_mode") or "summary_and_vault"),
                            "joined_at": str(pdict.get("joined_at") or ""),
                            "scope": str(tdict.get("scope") or ""),
                            "thread_title": str(tdict.get("title") or ""),
                        },
                    }
                )

        msg_ops: list[dict[str, Any]] = []
        for mrow in msg_rows:
            mdict = dict(mrow)
            raw_details = mdict.get("details")
            if isinstance(raw_details, str) and raw_details.strip():
                try:
                    parsed_details = json.loads(raw_details)
                    details_obj = parsed_details if isinstance(parsed_details, dict) else {}
                except ValueError:
                    details_obj = {}
            elif isinstance(raw_details, dict):
                details_obj = dict(raw_details)
            else:
                details_obj = {}
            msg_actor_node = str(mdict.get("actor_node_id") or "").strip().lower() or self._local_node_id
            msg_ops.append(
                {
                    "entity_type": "message",
                    "entity_id": str(mdict.get("id") or ""),
                    "origin_node_id": msg_actor_node,
                    "op_kind": "insert",
                    "payload": {
                        "id": str(mdict.get("id") or ""),
                        "message_id": str(mdict.get("id") or ""),
                        "thread_id": remote_thread_id,
                        "task_id": mdict.get("task_id"),
                        "parent_id": mdict.get("parent_id"),
                        "actor": str(mdict.get("actor") or ""),
                        "target": mdict.get("target"),
                        "kind": str(mdict.get("kind") or "chat"),
                        "text": str(mdict.get("text") or ""),
                        "at": str(mdict.get("at") or ""),
                        "details": details_obj,
                        "actor_node_id": msg_actor_node,
                        "turn_chain_id": str(mdict.get("turn_chain_id") or ""),
                        "hop_count": int(mdict.get("hop_count") or 0),
                        "scope": str(tdict.get("scope") or ""),
                        "thread_title": str(tdict.get("title") or ""),
                    },
                }
            )

        combined_ops = header_ops + msg_ops
        batch_id = f"legacy-{uuid.uuid4().hex[:14]}"
        try:
            push_env, included = pack_sync_push_envelope(
                batch_id=batch_id,
                sync_domain=DOMAIN_OWNER_THREAD,
                room_id="",
                ops=combined_ops,
                has_more=(message_offset + len(msg_ops)) < total_messages,
                in_reply_to=req_id,
                max_bytes=max_bytes,
            )
        except Fault:
            # Safety fallback if a single legacy message body is abnormally large: bound its text to fit <= max_bytes.
            if msg_ops:
                first_msg = dict(msg_ops[0])
                first_payload = dict(first_msg.get("payload") or {})
                first_payload["text"] = str(first_payload.get("text") or "")[:8000]
                first_msg["payload"] = first_payload
                combined_ops = header_ops + [first_msg]
            push_env, included = pack_sync_push_envelope(
                batch_id=batch_id,
                sync_domain=DOMAIN_OWNER_THREAD,
                room_id="",
                ops=combined_ops,
                has_more=(message_offset + 1) < total_messages,
                in_reply_to=req_id,
                max_bytes=max_bytes,
            )

        included_ops = combined_ops[:included]
        included_msg_count = sum(1 for item in included_ops if item.get("entity_type") == "message")
        next_offset = message_offset + included_msg_count
        has_more = next_offset < total_messages

        push_env["mode"] = "legacy_thread"
        push_env["thread_id"] = remote_thread_id
        push_env["in_reply_to"] = req_id
        push_env["message_offset"] = message_offset
        push_env["next_message_offset"] = next_offset
        push_env["total_messages"] = total_messages
        push_env["has_more"] = has_more
        push_env["source_node_id"] = self._local_node_id

        return {
            "ok": True,
            "mode": "legacy_thread",
            "thread_id": remote_thread_id,
            "ops_returned": included,
            "messages_returned": included_msg_count,
            "total_messages": total_messages,
            "has_more": has_more,
            "reply_envelope": push_env,
        }

    def handle_inbound_envelope(
        self,
        envelope: dict[str, Any],
        *,
        peer_node_id: str,
        trust_tier: str,
    ) -> dict[str, Any]:
        """Handle inbound E2EE `sync_push` / `sync_pull` / `sync_ack` envelopes with strict trust-tier ACL."""
        if not isinstance(envelope, dict):
            return {"ok": False, "error_code": "invalid_envelope", "error": "envelope must be a JSON object"}

        msg_type = str(envelope.get("type") or "").strip().lower()
        peer = str(peer_node_id or "").strip().lower()
        tier = str(trust_tier or "").strip().lower()
        sync_domain = str(envelope.get("sync_domain") or "").strip().lower()
        room_id = str(envelope.get("room_id") or "").strip()
        mode = str(envelope.get("mode") or "").strip().lower()

        if msg_type not in {"sync_push", "sync_pull", "sync_ack"}:
            return {"ok": False, "error_code": "unsupported_sync_type", "error": f"unsupported type: {msg_type}"}

        if msg_type == "sync_push":
            if mode == "legacy_thread":
                # Handled by caller of `pull_legacy_thread`; never pollute `sync_op_log` or `sync_peer_cursors`.
                resolved = self._resolve_legacy_waiter(str(envelope.get("in_reply_to") or ""), envelope)
                return {
                    "ok": True,
                    "mode": "legacy_thread",
                    "handled_by_waiter": resolved,
                }
            batch_id = str(envelope.get("batch_id") or "").strip()
            eff_room = room_id if sync_domain == DOMAIN_SHARED_ROOM else ""
            req_room_type = str(envelope.get("room_type") or "").strip().lower() or None
            playback_queue: list[dict[str, Any]] = []

            with self._lock, closing(self._connect()) as conn:
                allowed, err_code, req_kind = self._authorize_peer_domain(
                    conn,
                    peer_node_id=peer,
                    trust_tier=tier,
                    sync_domain=sync_domain,
                    room_id=eff_room,
                    write_intent=True,
                    room_type=req_room_type,
                )
                if not allowed:
                    err_text = f"拒绝节点 {peer}（{tier}）写入同步域 {sync_domain}：{err_code}"
                    return {
                        "ok": False,
                        "policy_denied": True,
                        "error_code": err_code,
                        "required_kind": req_kind,
                        "error": err_text,
                        "reply_envelope": {
                            "type": "sync_ack",
                            "sync_proto": SYNC_PROTO_VERSION,
                            "batch_id": batch_id,
                            "sync_domain": sync_domain,
                            "room_id": eff_room,
                            "acked_seq": 0,
                            "policy_denied": True,
                            "error_code": err_code,
                            "required_kind": req_kind,
                            "error": err_text,
                        },
                    }
                quota_ok, quota_err = self._check_storage_quota_locked(conn, peer_node_id=peer)
                if not quota_ok:
                    return {
                        "ok": False,
                        "error_code": quota_err,
                        "error": f"本地同步库已达安全容量上限：{quota_err}",
                    }
                try:
                    ops = unpack_sync_push_ops(envelope)
                except SyncError as exc:
                    err_msg = str(exc)
                    err_low = err_msg.lower()
                    err_code = "batch_ops_limit_exceeded" if ("batch limit" in err_low or "单批" in err_msg) else "invalid_batch_payload"
                    return {"ok": False, "error_code": err_code, "error": err_msg}

                applied_count = 0
                duplicate_count = 0
                conflict_count = 0
                rejected_ops: list[dict[str, str]] = []
                raw_to_seq = envelope.get("to_seq")
                if isinstance(raw_to_seq, bool) or raw_to_seq is None:
                    claimed_to_seq = 0
                else:
                    try:
                        claimed_to_seq = max(0, int(raw_to_seq))
                    except (TypeError, ValueError):
                        claimed_to_seq = 0

                # NEW-P0-02 / NEW-P1-02: Bound inbound to_seq against cursor + actual ops so malicious peers cannot poison cursors.
                cur_cursor = conn.execute(
                    "SELECT last_pulled_remote_seq FROM sync_peer_cursors WHERE peer_node_id=? AND sync_domain=? AND room_id=?",
                    (peer, sync_domain, eff_room),
                ).fetchone()
                prev_pulled_seq = int(cur_cursor["last_pulled_remote_seq"]) if cur_cursor is not None else 0
                if not ops:
                    max_remote_seq = 0
                else:
                    op_seqs = [
                        int(op["local_seq"])
                        for op in ops
                        if isinstance(op.get("local_seq"), int)
                        and not isinstance(op.get("local_seq"), bool)
                        and int(op["local_seq"]) > 0
                    ]
                    if claimed_to_seq > prev_pulled_seq + MAX_REMOTE_SEQ_STEP:
                        return {
                            "ok": False,
                            "error_code": "invalid_to_seq",
                            "error": f"入站 to_seq ({claimed_to_seq}) 超出单批允许单调推进上界",
                        }
                    if op_seqs:
                        actual_max_op_seq = max(op_seqs)
                        if claimed_to_seq > actual_max_op_seq + 1000:
                            return {
                                "ok": False,
                                "error_code": "invalid_to_seq",
                                "error": f"入站 to_seq ({claimed_to_seq}) 与实际 op 序号 ({actual_max_op_seq}) 不一致",
                            }
                        max_remote_seq = min(claimed_to_seq, actual_max_op_seq) if claimed_to_seq > 0 else actual_max_op_seq
                    else:
                        max_remote_seq = claimed_to_seq

                clock_skew_hit = False

                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    for op in ops:
                        outcome, detail = self._apply_single_remote_op(
                            conn,
                            op=op,
                            peer_node_id=peer,
                            trust_tier=tier,
                            sync_domain=sync_domain,
                            room_id=eff_room,
                            playback_sink=playback_queue,
                        )
                        if outcome == "applied":
                            applied_count += 1
                        elif outcome == "duplicate":
                            duplicate_count += 1
                        elif outcome == "conflict":
                            conflict_count += 1
                            applied_count += 1
                        else:
                            if detail == "clock_skew_exceeded":
                                clock_skew_hit = True
                            rejected_ops.append({"op_id": str(op.get("op_id") or ""), "reason": detail})

                    now_iso = timestamp()
                    if max_remote_seq > 0 and ops and not rejected_ops:
                        conn.execute(
                            """
                            INSERT INTO sync_peer_cursors(
                                peer_node_id, sync_domain, room_id, last_pulled_remote_seq, last_sync_at, last_error
                            ) VALUES (?, ?, ?, ?, ?, '')
                            ON CONFLICT(peer_node_id, sync_domain, room_id) DO UPDATE SET
                                last_pulled_remote_seq=CASE WHEN excluded.last_pulled_remote_seq > sync_peer_cursors.last_pulled_remote_seq
                                    THEN excluded.last_pulled_remote_seq ELSE sync_peer_cursors.last_pulled_remote_seq END,
                                last_sync_at=excluded.last_sync_at,
                                last_error=''
                            """,
                            (peer, sync_domain, eff_room, max_remote_seq, now_iso),
                        )
                    head_row = conn.execute(
                        "SELECT MAX(local_seq) AS head_seq, MAX(hlc) AS head_hlc FROM sync_op_log WHERE sync_domain=? AND room_id=?",
                        (sync_domain, eff_room),
                    ).fetchone()
                    local_head_seq = int(head_row["head_seq"] or 0) if head_row is not None else 0
                    local_head_hlc = str(head_row["head_hlc"] or self.clock.current_hlc()) if head_row is not None else self.clock.current_hlc()

            # Execute real local business playback outside sync.sqlite lock/transaction!
            playback_count = 0
            applied_entity_types: set[str] = set()
            applied_thread_ids: set[str] = set()
            for item in playback_queue:
                applied_entity_types.add(str(item.get("entity_type") or ""))
                p_obj = item.get("payload")
                if isinstance(p_obj, dict):
                    tid = p_obj.get("thread_id") or (item.get("entity_id") if item.get("entity_type") in THREAD_ENTITY_TYPES else "")
                    if tid:
                        applied_thread_ids.add(str(tid))
                if self._playback_remote_op(item):
                    playback_count += 1

            ack_env: dict[str, Any] = {
                "type": "sync_ack",
                "sync_proto": SYNC_PROTO_VERSION,
                "batch_id": batch_id,
                "sync_domain": sync_domain,
                "room_id": eff_room,
                "acked_seq": max_remote_seq if not rejected_ops else 0,
                "applied_count": applied_count,
                "duplicate_count": duplicate_count,
                "conflict_count": conflict_count,
                "rejected_ops": rejected_ops,
                "remote_head_seq": local_head_seq,
                "remote_head_hlc": local_head_hlc,
            }
            if clock_skew_hit:
                ack_env["error_code"] = "clock_skew_exceeded"
            if applied_count > 0:
                self._publish_event(
                    "sync.applied",
                    {
                        "peer_node_id": peer,
                        "sync_domain": sync_domain,
                        "room_id": eff_room,
                        "applied_count": applied_count,
                        "conflict_count": conflict_count,
                        "playback_count": playback_count,
                        "entity_types": sorted(applied_entity_types),
                        "thread_ids": sorted(applied_thread_ids),
                    },
                )
            self._publish_event(
                "sync.completed",
                {
                    "peer_node_id": peer,
                    "sync_domain": sync_domain,
                    "applied_count": applied_count,
                    "duplicate_count": duplicate_count,
                    "conflict_count": conflict_count,
                    "playback_count": playback_count,
                },
            )
            return {
                "ok": not bool(rejected_ops),
                "applied_count": applied_count,
                "duplicate_count": duplicate_count,
                "conflict_count": conflict_count,
                "playback_count": playback_count,
                "rejected_ops": rejected_ops,
                "error_code": "clock_skew_exceeded" if clock_skew_hit else "",
                "reply_envelope": ack_env,
            }

        if msg_type == "sync_pull":
            if mode == "legacy_thread":
                return self._handle_legacy_thread_pull(envelope, peer_node_id=peer, trust_tier=tier)
            req_id = str(envelope.get("req_id") or "").strip()
            try:
                after_seq = max(0, int(envelope.get("after_seq") or 0))
            except (TypeError, ValueError):
                after_seq = 0
            try:
                max_ops = max(1, min(int(envelope.get("max_ops") or DEFAULT_MAX_BATCH_OPS), MAX_OPS_PER_BATCH))
            except (TypeError, ValueError):
                max_ops = DEFAULT_MAX_BATCH_OPS
            try:
                max_bytes = max(1024, min(int(envelope.get("max_bytes") or MAX_SYNC_BATCH_BYTES), MAX_SYNC_BATCH_BYTES))
            except (TypeError, ValueError):
                max_bytes = MAX_SYNC_BATCH_BYTES

            with closing(self._connect()) as conn:
                allowed, err_code, req_kind = self._authorize_peer_domain(
                    conn,
                    peer_node_id=peer,
                    trust_tier=tier,
                    sync_domain=sync_domain,
                    room_id=room_id,
                    write_intent=False,
                )
                if not allowed:
                    eff_room = room_id if sync_domain == DOMAIN_SHARED_ROOM else ""
                    err_text = f"拒绝节点 {peer}（{tier}）拉取同步域 {sync_domain}：{err_code}"
                    return {
                        "ok": False,
                        "policy_denied": True,
                        "error_code": err_code,
                        "required_kind": req_kind,
                        "error": err_text,
                        "reply_envelope": {
                            "type": "sync_ack",
                            "sync_proto": SYNC_PROTO_VERSION,
                            "batch_id": req_id,
                            "in_reply_to": req_id,
                            "sync_domain": sync_domain,
                            "room_id": eff_room,
                            "acked_seq": 0,
                            "policy_denied": True,
                            "error_code": err_code,
                            "required_kind": req_kind,
                            "error": err_text,
                        },
                    }
                eff_room = room_id if sync_domain == DOMAIN_SHARED_ROOM else ""
                ops, _, redacted = self._collect_pending_ops_for_peer(
                    conn,
                    peer_node_id=peer,
                    trust_tier=tier,
                    sync_domain=sync_domain,
                    room_id=eff_room,
                    after_seq=after_seq,
                    limit=max_ops + 1,
                )
            has_more = len(ops) > max_ops
            ops_slice = ops[:max_ops]
            batch_id = f"batch-{uuid.uuid4().hex[:16]}"
            push_env, included = pack_sync_push_envelope(
                batch_id=batch_id,
                sync_domain=sync_domain,
                room_id=room_id if sync_domain == DOMAIN_SHARED_ROOM else "",
                ops=ops_slice,
                has_more=has_more,
                in_reply_to=req_id,
                max_bytes=max_bytes,
            )
            return {
                "ok": True,
                "ops_returned": included,
                "has_more": bool(push_env.get("has_more")),
                "redacted_ops": redacted,
                "reply_envelope": push_env,
            }

        # sync_ack
        batch_id = str(envelope.get("batch_id") or "").strip()
        in_reply_to = str(envelope.get("in_reply_to") or batch_id).strip()
        raw_acked_seq = envelope.get("acked_seq")
        if isinstance(raw_acked_seq, bool) or raw_acked_seq is None:
            acked_seq = 0
        else:
            try:
                acked_seq = max(0, int(raw_acked_seq))
            except (TypeError, ValueError):
                acked_seq = 0
        remote_head_hlc = str(envelope.get("remote_head_hlc") or "").strip()[:96]
        err_code = str(envelope.get("error_code") or "").strip()
        now_iso = timestamp()

        if mode == "legacy_thread":
            resolved = self._resolve_legacy_waiter(in_reply_to, envelope)
            return {
                "ok": False,
                "mode": "legacy_thread",
                "handled_by_waiter": resolved,
                "policy_denied_ack": bool(envelope.get("policy_denied")) or _is_policy_denied_code(err_code),
                "batch_id": batch_id,
                "acked_seq": 0,
                "error_code": err_code,
            }

        # Policy-denial ACK from remote peer: engage exponential backoff & circuit breaker WITHOUT echoing or local audit spam!
        if bool(envelope.get("policy_denied")) or _is_policy_denied_code(err_code):
            eff_room = room_id if sync_domain == DOMAIN_SHARED_ROOM else ""
            scope_key = _scope_for_domain(sync_domain, eff_room)
            reason = err_code or "policy_denied"
            backoff_state = self.record_policy_denial(peer, scope_key, reason)
            blocked_until = float(backoff_state.get("blocked_until") or 0.0)
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                if batch_id:
                    conn.execute(
                        """
                        UPDATE sync_outbox_batches
                        SET status='failed_retry', last_error=?, next_retry_at=?, updated_at=?
                        WHERE batch_id=? AND peer_node_id=?
                        """,
                        (reason, blocked_until, now_iso, batch_id, peer),
                    )
                if sync_domain in VALID_SYNC_DOMAINS:
                    conn.execute(
                        """
                        INSERT INTO sync_peer_cursors(
                            peer_node_id, sync_domain, room_id, next_retry_at, last_error
                        ) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(peer_node_id, sync_domain, room_id) DO UPDATE SET
                            next_retry_at=MAX(sync_peer_cursors.next_retry_at, excluded.next_retry_at),
                            last_error=excluded.last_error
                        """,
                        (peer, sync_domain, eff_room, blocked_until, reason),
                    )
            return {
                "ok": False,
                "policy_denied_ack": True,
                "batch_id": batch_id,
                "acked_seq": 0,
                "error_code": reason,
                "blocked_until": blocked_until,
                "denial_count": int(backoff_state.get("denial_count") or 1),
                "circuit_open": bool(backoff_state.get("circuit_open")),
            }

        with self._lock, closing(self._connect()) as conn:
            allowed, auth_err, req_kind = self._authorize_peer_domain(
                conn,
                peer_node_id=peer,
                trust_tier=tier,
                sync_domain=sync_domain,
                room_id=room_id,
                write_intent=False,
            )
            if not allowed:
                return {
                    "ok": False,
                    "policy_denied": True,
                    "error_code": auth_err,
                    "required_kind": req_kind,
                    "error": f"拒绝节点 {peer}（{tier}）确认同步域 {sync_domain}：{auth_err}",
                }
            eff_room = room_id if sync_domain == DOMAIN_SHARED_ROOM else ""
            # NEW-P0-02 / NEW-P1-02: Strictly validate acked_seq against actual local head and batch_id bounds!
            head_row = conn.execute(
                "SELECT COALESCE(MAX(local_seq), 0) AS mx FROM sync_op_log WHERE sync_domain=? AND room_id=?",
                (sync_domain, eff_room),
            ).fetchone()
            local_head_seq = int(head_row["mx"] or 0) if head_row is not None else 0
            batch_row = (
                conn.execute(
                    """
                    SELECT batch_id, to_local_seq, sync_domain, room_id FROM sync_outbox_batches
                    WHERE batch_id=? AND peer_node_id=?
                    """,
                    (batch_id, peer),
                ).fetchone()
                if batch_id
                else None
            )
            if acked_seq > 0 and not err_code:
                if acked_seq > local_head_seq:
                    return {
                        "ok": False,
                        "batch_id": batch_id,
                        "acked_seq": 0,
                        "error_code": "invalid_acked_seq",
                        "error": f"acked_seq ({acked_seq}) 超出本地实际序列上限 ({local_head_seq})",
                    }
                if batch_row is not None:
                    if str(batch_row["sync_domain"]) != sync_domain or str(batch_row["room_id"]) != eff_room:
                        return {
                            "ok": False,
                            "batch_id": batch_id,
                            "acked_seq": 0,
                            "error_code": "batch_domain_mismatch",
                            "error": "sync_ack batch_id 与同步域不匹配",
                        }
                    if acked_seq > int(batch_row["to_local_seq"]):
                        return {
                            "ok": False,
                            "batch_id": batch_id,
                            "acked_seq": 0,
                            "error_code": "invalid_acked_seq",
                            "error": f"acked_seq ({acked_seq}) 超出批次上限 ({batch_row['to_local_seq']})",
                        }

            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if batch_id and batch_row is not None:
                    new_batch_status = "acked" if not err_code else "failed_retry"
                    conn.execute(
                        """
                        UPDATE sync_outbox_batches
                        SET status=?, last_error=?, updated_at=?
                        WHERE batch_id=? AND peer_node_id=?
                        """,
                        (new_batch_status, err_code, now_iso, batch_id, peer),
                    )
                if acked_seq > 0 and not err_code:
                    # Also resolve any older failed_retry / queued batches already subsumed by validated acked_seq.
                    conn.execute(
                        """
                        UPDATE sync_outbox_batches
                        SET status='acked', last_error='', updated_at=?
                        WHERE peer_node_id=? AND sync_domain=? AND room_id=?
                          AND to_local_seq<=? AND status IN ('queued', 'in_flight', 'failed_retry')
                        """,
                        (now_iso, peer, sync_domain, eff_room, acked_seq),
                    )
                    conn.execute(
                        """
                        INSERT INTO sync_peer_cursors(
                            peer_node_id, sync_domain, room_id,
                            last_pushed_local_seq, last_remote_head_hlc,
                            pending_retry_count, next_retry_at, last_sync_at, last_error
                        ) VALUES (?, ?, ?, ?, ?, 0, 0.0, ?, '')
                        ON CONFLICT(peer_node_id, sync_domain, room_id) DO UPDATE SET
                            last_pushed_local_seq=CASE WHEN excluded.last_pushed_local_seq > sync_peer_cursors.last_pushed_local_seq
                                THEN excluded.last_pushed_local_seq ELSE sync_peer_cursors.last_pushed_local_seq END,
                            last_remote_head_hlc=CASE WHEN excluded.last_remote_head_hlc<>''
                                THEN excluded.last_remote_head_hlc ELSE sync_peer_cursors.last_remote_head_hlc END,
                            pending_retry_count=0,
                            next_retry_at=0.0,
                            last_sync_at=excluded.last_sync_at,
                            last_error=''
                        """,
                        (peer, sync_domain, eff_room, acked_seq, remote_head_hlc, now_iso),
                    )
                elif err_code:
                    conn.execute(
                        """
                        INSERT INTO sync_peer_cursors(
                            peer_node_id, sync_domain, room_id, last_error
                        ) VALUES (?, ?, ?, ?)
                        ON CONFLICT(peer_node_id, sync_domain, room_id) DO UPDATE SET
                            last_error=excluded.last_error
                        """,
                        (peer, sync_domain, eff_room, err_code),
                    )
        return {
            "ok": not bool(err_code),
            "batch_id": batch_id,
            "acked_seq": acked_seq,
            "error_code": err_code,
        }


# ---------------------------------------------------------------------------
# Phase 1B Standalone Utilities: Chunked Vault Blob Fetch & On-Demand Legacy Thread Pull
# ---------------------------------------------------------------------------


def _resolve_store_db_connection(
    state: Path,
    *,
    store: Any | None = None,
    transport: Any | None = None,
) -> tuple[Callable[[], sqlite3.Connection] | None, Any | None]:
    """Resolve a SQLite connection factory for `central.sqlite` (preferring an active `Store` instance)."""
    if store is not None and hasattr(store, "_connect"):
        return store._connect, store
    srv = getattr(transport, "server", None) if transport is not None else None
    srv_store = getattr(srv, "store", None) if srv is not None else None
    if srv_store is not None and hasattr(srv_store, "_connect"):
        return srv_store._connect, srv_store
    central_db = state / "central.sqlite"
    if central_db.is_file():
        def _open_central() -> sqlite3.Connection:
            conn = sqlite3.connect(str(central_db), timeout=30.0)
            conn.row_factory = sqlite3.Row
            configure_connection(conn, central_db)
            return conn
        return _open_central, None
    return None, None


def fetch_vault_blob_chunked(
    transport: Any,
    peer_node_id: str,
    sha256: str,
    *,
    state_dir: Path | str,
    chunk_size: int = MAX_VAULT_CHUNK_BYTES,
    room_id: str = "",
    file_path: str = "",
    store: Any | None = None,
    wait_seconds: float = 15.0,
    allow_loopback: bool | None = None,
) -> dict[str, Any]:
    """Fetch a Vault blob from `peer_node_id` in `<= 128 KiB` chunks with streaming SHA-256 verification and atomic write.

    Verifies full-file SHA-256 and inbound Fail-Closed DLP inside `vault/.quarantine` before atomically
    committing to `vault/blobs/sha256/<ab>/<sha256>`, updating `vault_blobs` / `project_memory.storage_state='local'`,
    and materializing non-conflicting human-readable Vault files.
    """
    from . import handoff_ledger, vault

    clean_peer = str(peer_node_id or "").strip().lower()
    if not clean_peer:
        raise Fault(400, "缺少目标 peer_node_id")
    clean_sha = str(sha256 or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(clean_sha):
        raise Fault(400, f"非法的 Vault Blob sha256：{sha256!r}")
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size < 1 or chunk_size > MAX_VAULT_CHUNK_BYTES:
        raise Fault(400, f"chunk_size 必须为 1..{MAX_VAULT_CHUNK_BYTES} 之间的整数")

    state = Path(state_dir)
    vroot = vault.ensure_vault_dirs(state)
    blob_rel = f"blobs/sha256/{clean_sha[:2]}/{clean_sha}"
    blob_path = vault.validate_safe_rel_path(vroot, blob_rel, allow_no_suffix=True)
    quarantine_dir = vroot / ".quarantine"
    ensure_private_dir(quarantine_dir)

    verified_bytes: bytes | None = None
    already_local = False
    chunks_fetched = 0
    total_written = 0

    if blob_path.is_file() and not vault._is_link_or_junction(blob_path):
        existing_bytes = vault._safe_read_bytes(vroot, blob_rel, allow_no_suffix=True)
        if hashlib.sha256(existing_bytes).hexdigest() == clean_sha:
            verified_bytes = existing_bytes
            total_written = len(existing_bytes)
            already_local = True

    if verified_bytes is None:
        tmp_path = quarantine_dir / f"fetch-{clean_sha[:12]}-{uuid.uuid4().hex[:10]}.part"
        hasher = hashlib.sha256()
        offset = 0
        expected_total: int | None = None
        max_chunks = (MAX_VAULT_FETCH_BYTES // chunk_size) + 4

        try:
            with tmp_path.open("wb") as fh:
                while True:
                    if chunks_fetched >= max_chunks:
                        raise Fault(502, "Vault Blob 分块拉取超过最大分片安全上限")
                    req_payload: dict[str, Any] = {
                        "sha256": clean_sha,
                        "offset": offset,
                        "length": chunk_size,
                    }
                    if room_id:
                        req_payload["room_id"] = str(room_id).strip()

                    send_kwargs: dict[str, Any] = {"wait_seconds": wait_seconds}
                    if allow_loopback is not None:
                        send_kwargs["allow_loopback"] = allow_loopback
                    cmd_res = transport.send_command(clean_peer, "vault_blob_fetch", req_payload, **send_kwargs)

                    if not isinstance(cmd_res, dict):
                        raise Fault(502, "vault_blob_fetch 返回无效响应")
                    reply = cmd_res.get("reply") if isinstance(cmd_res.get("reply"), dict) else {}
                    if not cmd_res.get("ok") or not reply.get("ok"):
                        is_denied = bool(
                            cmd_res.get("policy_denied")
                            or reply.get("policy_denied")
                            or reply.get("dlp_blocked")
                        )
                        err_code = str(reply.get("error_code") or "")
                        err_msg = str(
                            reply.get("error")
                            or cmd_res.get("error")
                            or f"拉取 Vault Blob 失败：{err_code or 'unknown_error'}"
                        )
                        if is_denied or err_code in {"dlp_blocked", "policy_denied"}:
                            raise Fault(403, err_msg)
                        if err_code == "blob_not_found":
                            raise Fault(404, err_msg)
                        raise Fault(502, err_msg)

                    reply_sha = str(reply.get("sha256") or "").strip().lower()
                    if reply_sha != clean_sha:
                        raise Fault(502, f"远端返回 sha256 不匹配：期望 {clean_sha[:12]}，实际 {reply_sha[:12]}")

                    raw_total = reply.get("total_bytes")
                    if isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 0 or raw_total > MAX_VAULT_FETCH_BYTES:
                        raise Fault(502, f"远端返回非法 total_bytes：{raw_total!r}")
                    if expected_total is None:
                        expected_total = raw_total
                    elif raw_total != expected_total:
                        raise Fault(502, f"分片过程中 total_bytes 发生漂移：{expected_total} -> {raw_total}")

                    chunk_b64 = str(reply.get("chunk_b64") or "")
                    try:
                        chunk_bytes = base64.b64decode(chunk_b64.encode("ascii"), validate=True)
                    except Exception as exc:
                        raise Fault(502, f"Vault 分块 base64 解码失败：{exc}") from exc

                    if len(chunk_bytes) > chunk_size or len(chunk_bytes) > MAX_VAULT_CHUNK_BYTES:
                        raise Fault(502, f"远端返回分块长度 ({len(chunk_bytes)}) 超出上限 ({chunk_size})")
                    expected_chunk_sha = str(reply.get("chunk_sha256") or "").strip().lower()
                    if expected_chunk_sha and hashlib.sha256(chunk_bytes).hexdigest() != expected_chunk_sha:
                        raise Fault(502, "Vault 单片 chunk_sha256 完整性校验失败")

                    if total_written + len(chunk_bytes) > MAX_VAULT_FETCH_BYTES or total_written + len(chunk_bytes) > expected_total:
                        raise Fault(502, "远端返回分块累计字节数超出声明总长度")

                    if chunk_bytes:
                        fh.write(chunk_bytes)
                        hasher.update(chunk_bytes)
                        total_written += len(chunk_bytes)
                        offset += len(chunk_bytes)
                    chunks_fetched += 1

                    eof = bool(reply.get("eof"))
                    if eof or offset >= expected_total:
                        break
                    if not chunk_bytes:
                        raise Fault(502, "远端返回空分块但未标记 eof")
                fh.flush()

            if expected_total is None or total_written != expected_total:
                raise Fault(502, f"Vault Blob 字节数不完整：实际 {total_written}，期望 {expected_total}")

            actual_sha = hasher.hexdigest()
            if actual_sha != clean_sha:
                raise Fault(502, f"Vault Blob 全量 SHA-256 校验失败：期望 {clean_sha[:12]}，实际 {actual_sha[:12]}")

            raw_downloaded = tmp_path.read_bytes()
            try:
                decoded_text = raw_downloaded.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Fault(403, "入站 Vault Blob 非合法 UTF-8 文本，已按 Fail-Closed DLP 拒收") from exc
            clean_dlp, dlp_reason = vault.scan_vault_dlp(decoded_text)
            if not clean_dlp:
                raise Fault(403, f"入站 Vault Blob 命中 DLP 拦截：{dlp_reason}")

            ensure_private_dir(blob_path.parent)
            if vault._is_link_or_junction(blob_path.parent) or vault._is_link_or_junction(blob_path):
                raise Fault(403, "目标 Vault Blob 路径包含符号链接或目录联接，拒绝落盘")
            os.replace(tmp_path, blob_path)
            verified_bytes = raw_downloaded
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass

    # Reconcile local central.sqlite (`vault_blobs` + `project_memory.storage_state='local'`) & materialize files.
    materialized_paths: list[str] = []
    updated_memory_ids: list[str] = []
    resolved_mime = "text/markdown"
    candidate_rel_paths: list[str] = []
    clean_arg_path = _sanitize_vault_rel_path(file_path)
    if clean_arg_path:
        candidate_rel_paths.append(clean_arg_path)

    conn_factory, resolved_store = _resolve_store_db_connection(state, store=store, transport=transport)
    if conn_factory is not None:
        if resolved_store is not None:
            try:
                handoff_ledger.setup(resolved_store)
            except Exception:
                pass
        now_iso = timestamp()
        with closing(conn_factory()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            has_vb = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vault_blobs'"
            ).fetchone()
            has_pm = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_memory'"
            ).fetchone()
            if has_pm is not None:
                _ensure_project_memory_storage_state_col(conn)
                pm_rows = conn.execute(
                    "SELECT id, file_path, mime_type FROM project_memory WHERE sha256=?",
                    (clean_sha,),
                ).fetchall()
                for prow in pm_rows:
                    updated_memory_ids.append(str(prow["id"]))
                    if prow["mime_type"]:
                        resolved_mime = str(prow["mime_type"])
                    rel_p = _sanitize_vault_rel_path(prow["file_path"])
                    if rel_p and rel_p not in candidate_rel_paths:
                        candidate_rel_paths.append(rel_p)
                if pm_rows:
                    conn.execute(
                        "UPDATE project_memory SET storage_state='local', updated_at=? WHERE sha256=?",
                        (now_iso, clean_sha),
                    )
            if has_vb is not None:
                vault._upsert_vault_blob_in_conn(
                    conn,
                    sha256=clean_sha,
                    size_bytes=total_written,
                    mime_type=resolved_mime,
                    blob_rel=blob_rel,
                    origin_node_id=clean_peer,
                    now=now_iso,
                )

    for rel_p in candidate_rel_paths:
        try:
            target_file = vault.validate_safe_rel_path(vroot, rel_p, allow_no_suffix=False)
            if target_file.is_file() and not vault._is_link_or_junction(target_file):
                existing_file_sha = hashlib.sha256(
                    vault._safe_read_bytes(vroot, rel_p, allow_no_suffix=False)
                ).hexdigest()
                if existing_file_sha == clean_sha:
                    materialized_paths.append(rel_p)
                continue
            vault._safe_write_bytes(vroot, rel_p, verified_bytes, allow_no_suffix=False)
            materialized_paths.append(rel_p)
        except Exception:
            continue

    return {
        "ok": True,
        "peer_node_id": clean_peer,
        "sha256": clean_sha,
        "blob_path": str(blob_path),
        "blob_rel_path": blob_rel,
        "size_bytes": total_written,
        "chunks_fetched": chunks_fetched,
        "already_local": already_local,
        "materialized_paths": materialized_paths,
        "updated_memory_ids": updated_memory_ids,
        "mime_type": resolved_mime,
        "dlp_status": "clean",
    }


def pull_legacy_thread(
    store: Any,
    transport: Any,
    peer_node_id: str,
    remote_thread_id: str,
    *,
    wait_seconds: float = 15.0,
    max_pages: int = 100,
    max_messages_per_page: int = DEFAULT_MAX_BATCH_OPS,
    allow_loopback: bool | None = None,
) -> dict[str, Any]:
    """On-demand import of ONE legacy thread (thread + messages + participants) from `peer_node_id` without backfilling the whole DB.

    Idempotent: repeated calls for the same `remote_thread_id` skip already-imported messages and participants.
    Strictly `owner_self` only on the responder (`external_peer` is rejected with 403 + policy audit).
    """
    from . import discussion_v36

    if store is None or not hasattr(store, "apply_synced_thread") or not hasattr(store, "apply_synced_message"):
        raise Fault(400, "缺少可用的本地 Store 实例")
    clean_peer = str(peer_node_id or "").strip().lower()
    if not clean_peer:
        raise Fault(400, "缺少目标 peer_node_id")
    clean_tid = str(remote_thread_id or "").strip()
    if not clean_tid or len(clean_tid) > 128:
        raise Fault(400, f"非法的远端旧帖 thread_id：{remote_thread_id!r}")

    eff_page_size = max(1, min(int(max_messages_per_page or DEFAULT_MAX_BATCH_OPS), MAX_OPS_PER_BATCH))
    eff_max_pages = max(1, min(int(max_pages or 100), 1000))
    eff_wait = max(0.5, float(wait_seconds or 15.0))

    srv = getattr(transport, "server", None)
    local_sync_eng = getattr(srv, "sync_engine", None) if srv is not None else None
    if local_sync_eng is None and srv is not None:
        getter = getattr(srv, "get_sync_engine", None)
        if callable(getter):
            try:
                local_sync_eng = getter()
            except Exception:
                local_sync_eng = None

    discussion_v36.setup(store)

    msg_offset = 0
    pages_fetched = 0
    thread_imported = False
    thread_created = False
    messages_imported = 0
    messages_duplicate = 0
    participants_imported = 0
    total_messages = 0

    while pages_fetched < eff_max_pages:
        req_id = f"leg-{uuid.uuid4().hex[:14]}"
        pull_env: dict[str, Any] = {
            "type": "sync_pull",
            "sync_proto": SYNC_PROTO_VERSION,
            "mode": "legacy_thread",
            "req_id": req_id,
            "sync_domain": DOMAIN_OWNER_THREAD,
            "room_id": "",
            "thread_id": clean_tid,
            "message_offset": msg_offset,
            "max_messages": eff_page_size,
            "max_bytes": MAX_SYNC_BATCH_BYTES,
        }

        waiter_ev: threading.Event | None = None
        waiter_box: dict[str, Any] | None = None
        if local_sync_eng is not None and hasattr(local_sync_eng, "_register_legacy_waiter"):
            waiter_ev, waiter_box = local_sync_eng._register_legacy_waiter(req_id)

        try:
            send_kwargs: dict[str, Any] = {"read_timeout": min(eff_wait + 2.0, 30.0)}
            if allow_loopback is not None:
                send_kwargs["allow_loopback"] = allow_loopback
            delivery = transport.send_envelope(clean_peer, pull_env, **send_kwargs)
            reply_env = delivery.get("inline_reply") if isinstance(delivery, dict) else None
            if not isinstance(reply_env, dict) and waiter_ev is not None and waiter_box is not None:
                if waiter_ev.wait(timeout=eff_wait):
                    cand = waiter_box.get("envelope")
                    if isinstance(cand, dict):
                        reply_env = cand
        finally:
            if local_sync_eng is not None and hasattr(local_sync_eng, "_pop_legacy_waiter"):
                local_sync_eng._pop_legacy_waiter(req_id)

        if not isinstance(reply_env, dict):
            raise Fault(504, f"等待节点 {clean_peer} 返回历史旧帖 {clean_tid} 超时")

        reply_type = str(reply_env.get("type") or "").strip().lower()
        if reply_type == "sync_ack":
            err_code = str(reply_env.get("error_code") or "").strip()
            err_msg = str(reply_env.get("error") or err_code or "拉取历史旧帖失败")
            if bool(reply_env.get("policy_denied")) or _is_policy_denied_code(err_code):
                raise Fault(403, err_msg)
            if err_code == "thread_not_found":
                raise Fault(404, err_msg)
            raise Fault(502, err_msg)

        if reply_type != "sync_push":
            raise Fault(502, f"远端返回非预期历史旧帖响应类型：{reply_type!r}")

        ops = unpack_sync_push_ops(reply_env)
        source_node = str(reply_env.get("source_node_id") or clean_peer).strip().lower()
        total_messages = int(reply_env.get("total_messages") or total_messages)
        pages_fetched += 1

        for op in ops:
            et = str(op.get("entity_type") or "").strip().lower()
            op_origin = str(op.get("origin_node_id") or source_node).strip().lower()
            payload = op.get("payload") if isinstance(op.get("payload"), dict) else {}
            if et in THREAD_ENTITY_TYPES:
                res = store.apply_synced_thread(payload, op_origin)
                if res.get("ok"):
                    thread_imported = True
                    if res.get("created"):
                        thread_created = True
                raw_hops = payload.get("max_agent_hops")
                if isinstance(raw_hops, int) and not isinstance(raw_hops, bool) and 0 <= raw_hops <= 8:
                    with closing(store._connect()) as sconn, sconn:
                        sconn.execute(
                            "UPDATE threads SET max_agent_hops=? WHERE id=?",
                            (raw_hops, clean_tid),
                        )
            elif et in THREAD_PARTICIPANT_ENTITY_TYPES:
                p_actor = str(payload.get("actor") or "").strip()
                p_node = str(payload.get("node_id") or "").strip().lower()
                p_inviter = str(payload.get("invited_by") or op_origin).strip()[:128]
                p_mode = str(payload.get("context_mode") or "summary_and_vault").strip()
                if p_mode not in discussion_v36.VALID_CONTEXT_MODES:
                    p_mode = "summary_and_vault"
                p_joined = str(payload.get("joined_at") or timestamp()).strip()[:64] or timestamp()
                if p_actor:
                    with closing(store._connect()) as sconn, sconn:
                        sconn.execute("BEGIN IMMEDIATE")
                        exists = sconn.execute(
                            "SELECT 1 FROM thread_participants WHERE thread_id=? AND actor=? AND node_id=?",
                            (clean_tid, p_actor, p_node),
                        ).fetchone()
                        if exists is None:
                            sconn.execute(
                                "INSERT INTO thread_participants("
                                "thread_id, actor, node_id, invited_by, context_mode, joined_at"
                                ") VALUES (?, ?, ?, ?, ?, ?)",
                                (clean_tid, p_actor, p_node, p_inviter, p_mode, p_joined),
                            )
                            participants_imported += 1
            elif et in MESSAGE_ENTITY_TYPES:
                m_payload = dict(payload)
                m_payload.setdefault("thread_id", clean_tid)
                m_payload.setdefault("actor_node_id", op_origin)
                m_res = store.apply_synced_message(m_payload, op_origin)
                if m_res.get("applied"):
                    messages_imported += 1
                elif m_res.get("duplicate"):
                    messages_duplicate += 1

        has_more = bool(reply_env.get("has_more"))
        next_offset = int(reply_env.get("next_message_offset") or 0)
        if not has_more or next_offset <= msg_offset:
            break
        msg_offset = next_offset

    return {
        "ok": True,
        "peer_node_id": clean_peer,
        "thread_id": clean_tid,
        "thread_imported": thread_imported,
        "thread_created": thread_created,
        "messages_imported": messages_imported,
        "messages_duplicate": messages_duplicate,
        "total_messages": total_messages,
        "participants_imported": participants_imported,
        "pages_fetched": pages_fetched,
    }

