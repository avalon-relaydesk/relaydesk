"""Local-First memory sync bridge between Saber CoreMemoryStore and Avalon SyncEngine.

Frozen Cross-Track Contract (shared with `desk/sync_engine.py`):
- `apply_remote_sync_op(state_dir, op_dict) -> dict`
- `emit_local_memory_sync_op(state_dir, op_dict) -> dict`
- Unified `op_kind` set: ``{"upsert", "insert", "patch", "tombstone", "supersede"}``
- Strictly excludes ``node_identity`` AND ``charter_notes`` on both outbound emit and inbound apply.

STRICT RULE: ZERO ``google.adk`` / ``google.genai`` imports and ZERO OS-only top-level imports.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import socket
import sqlite3
import threading
from typing import Any

from .memory_fts import (
    compute_content_hash,
    default_importance_for_category,
    infer_memory_tier,
)

logger = logging.getLogger("saber_agent.memory_sync_bridge")

SYNC_SCHEMA_VERSION: str = "avalon-mem-sync-v1"
SYNC_EXCLUDED_CORE_BLOCKS: frozenset[str] = frozenset({"node_identity", "charter_notes"})
VALID_SYNC_OP_KINDS: frozenset[str] = frozenset({"upsert", "insert", "patch", "tombstone", "supersede"})
SABER_CORE_ENTITY_TYPES: frozenset[str] = frozenset({"core_block", "saber_core_block"})
SABER_MEMORY_ENTITY_TYPES: frozenset[str] = frozenset({"memory", "saber_memory"})
_OWNER_TIERS: frozenset[str] = frozenset({"owner_self", "local_owner", "owner"})
_NODE_ID_SAFE_RE = re.compile(r"[^a-z0-9._-]+")

_PROVIDER_LOCK = threading.Lock()
_SYNC_ENGINE_PROVIDER: Callable[[Path], Any] | None = None
_SYNC_ENGINE_CACHE: dict[str, Any] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def normalize_op_kind(raw_kind: str | None) -> str:
    """Normalize unified sync `op_kind` (accepts legacy `delete` -> `tombstone`)."""
    clean = str(raw_kind or "upsert").strip().lower()
    if clean == "delete":
        return "tombstone"
    return clean


def _normalize_node_id(raw: str) -> str:
    cleaned = _NODE_ID_SAFE_RE.sub("-", str(raw or "").strip().lower()).strip(".-_")
    if not cleaned or cleaned in {"node-.relay", "node-relay", ".relay"}:
        return ""
    if not cleaned[0].isalnum():
        cleaned = f"n-{cleaned}"
    return cleaned[:48]


def _resolve_local_node_id(state_dir: Path, explicit: str = "") -> str:
    """Resolve a real, non-placeholder local node_id (never falls back to `'node-.relay'`)."""
    for cand in (explicit, os.environ.get("AVALON_NODE_ID", "")):
        norm = _normalize_node_id(cand)
        if norm:
            return norm

    # Check existing sync_local_clock for an already established real node_id.
    sync_db = state_dir / "sync.sqlite"
    if sync_db.is_file():
        try:
            with closing(sqlite3.connect(str(sync_db), timeout=2.0)) as conn:
                row = conn.execute(
                    "SELECT node_id FROM sync_local_clock WHERE singleton=1"
                ).fetchone()
                if row and row[0]:
                    norm = _normalize_node_id(str(row[0]))
                    if norm:
                        return norm
        except sqlite3.Error:
            pass

    # Check federation identity tables when present.
    for db_name in ("node_federation.sqlite", "central.sqlite"):
        db_file = state_dir / db_name
        if not db_file.is_file():
            continue
        try:
            with closing(sqlite3.connect(str(db_file), timeout=2.0)) as conn:
                for sql in (
                    "SELECT node_id FROM federated_nodes WHERE role='hub' LIMIT 1",
                    "SELECT value FROM kv_meta WHERE key='local_node_id' LIMIT 1",
                ):
                    try:
                        row = conn.execute(sql).fetchone()
                        if row and row[0]:
                            norm = _normalize_node_id(str(row[0]))
                            if norm:
                                return norm
                    except sqlite3.Error:
                        continue
        except sqlite3.Error:
            pass

    host = _normalize_node_id(socket.gethostname() or "local")
    return f"node-{host}" if host and not host.startswith("node-") else (host or "node-local")


def set_sync_engine_provider(provider: Callable[[Path], Any] | None) -> None:
    """Register an optional external provider returning a live SyncEngine for a given state_dir."""
    with _PROVIDER_LOCK:
        global _SYNC_ENGINE_PROVIDER
        _SYNC_ENGINE_PROVIDER = provider
        _SYNC_ENGINE_CACHE.clear()


def _get_or_create_sync_engine(state_dir: Path, *, origin_node_id: str = "") -> Any:
    resolved_dir = Path(state_dir).resolve(strict=False)
    cache_key = str(resolved_dir).lower()
    with _PROVIDER_LOCK:
        provider = _SYNC_ENGINE_PROVIDER
    if callable(provider):
        try:
            eng = provider(resolved_dir)
            if eng is not None:
                return eng
        except Exception as exc:
            logger.debug("External sync engine provider failed: %s", exc)

    with _PROVIDER_LOCK:
        cached = _SYNC_ENGINE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        from desk.sync_engine import SyncEngine
    except Exception as exc:
        logger.debug("desk.sync_engine unavailable for memory sync emit: %s", exc)
        return None

    local_node = _resolve_local_node_id(resolved_dir, explicit=origin_node_id)
    try:
        eng = SyncEngine(resolved_dir, local_node_id=local_node)
    except Exception as exc:
        logger.debug("Failed to initialize SyncEngine at %s: %s", resolved_dir, exc)
        return None

    with _PROVIDER_LOCK:
        if len(_SYNC_ENGINE_CACHE) > 32:
            _SYNC_ENGINE_CACHE.clear()
        _SYNC_ENGINE_CACHE[cache_key] = eng
    return eng


def build_core_block_sync_op(
    block: Mapping[str, Any],
    *,
    op_kind: str = "upsert",
    origin_node_id: str = "",
) -> dict[str, Any]:
    """Build a unified sync operation dictionary for a Saber Core Memory block."""
    key = str(block.get("block") or block.get("block_key") or "").strip()
    content = str(block.get("content") or "")
    upd = str(block.get("updated_at") or _utc_now())
    c_hash = compute_content_hash(content, f"core_block:{key}")
    eff_kind = normalize_op_kind(op_kind)
    return {
        "op_id": f"memop_block_{key}_{c_hash[:10]}",
        "schema_version": SYNC_SCHEMA_VERSION,
        "sync_domain": "saber_core",
        "entity_type": "core_block",
        "op_kind": eff_kind,
        "op_type": eff_kind,
        "entity_id": key,
        "origin_node_id": _normalize_node_id(origin_node_id),
        "updated_at": upd,
        "content_hash": c_hash,
        "owner_only": True,
        "payload": {
            "block_key": key,
            "content": content,
            "updated_at": upd,
            "updated_by": str(block.get("updated_by") or "owner"),
        },
    }


def build_memory_sync_op(
    item: Mapping[str, Any],
    *,
    op_kind: str | None = None,
    origin_node_id: str = "",
) -> dict[str, Any]:
    """Build a unified sync operation dictionary for a Saber long-term memory entry."""
    mid = str(item.get("id") or "").strip()
    superseded_by = str(item.get("superseded_by") or "")
    eff_kind = normalize_op_kind(op_kind if op_kind else ("supersede" if superseded_by else "upsert"))
    c_hash = str(item.get("content_hash") or compute_content_hash(str(item.get("content") or ""), str(item.get("category") or "")))
    upd = str(item.get("updated_at") or item.get("created_at") or _utc_now())
    return {
        "op_id": f"memop_mem_{mid}_{c_hash[:8]}",
        "schema_version": SYNC_SCHEMA_VERSION,
        "sync_domain": "saber_memory",
        "entity_type": "memory",
        "op_kind": eff_kind,
        "op_type": eff_kind,
        "entity_id": mid,
        "origin_node_id": _normalize_node_id(origin_node_id),
        "updated_at": upd,
        "content_hash": c_hash,
        "owner_only": True,
        "payload": {
            "id": mid,
            "app_name": str(item.get("app_name") or "avalon_saber"),
            "user_id": str(item.get("user_id") or "owner"),
            "category": str(item.get("category") or "experience"),
            "memory_tier": str(item.get("memory_tier") or "episodic"),
            "content": str(item.get("content") or ""),
            "source_run_id": str(item.get("source_run_id") or ""),
            "metadata": dict(item.get("metadata") or {}) if isinstance(item.get("metadata"), Mapping) else {},
            "importance": float(item.get("importance", 0.55)),
            "pinned": bool(item.get("pinned", False)),
            "access_count": int(item.get("access_count", 0)),
            "last_accessed_at": str(item.get("last_accessed_at") or ""),
            "valid_from": str(item.get("valid_from") or item.get("created_at") or upd),
            "valid_until": str(item.get("valid_until") or ""),
            "superseded_by": superseded_by,
            "subject_key": str(item.get("subject_key") or ""),
            "content_hash": c_hash,
            "created_at": str(item.get("created_at") or upd),
            "updated_at": upd,
        },
    }


def emit_local_memory_sync_op(
    state_dir: str | Path,
    op_dict: Mapping[str, Any],
    *,
    sync_engine: Any = None,
) -> dict[str, Any]:
    """Frozen Public API: record a local Saber memory/core-block mutation into `sync_op_log`.

    Strictly excludes `node_identity` and `charter_notes`. Never raises into caller memory transactions.
    """
    if not isinstance(op_dict, Mapping):
        return {"ok": False, "emitted": False, "reason": "invalid_op_payload"}

    entity_type = str(op_dict.get("entity_type") or "").strip().lower()
    entity_id = str(op_dict.get("entity_id") or "").strip()
    raw_kind = op_dict.get("op_kind") if op_dict.get("op_kind") is not None else op_dict.get("op_type")
    op_kind = normalize_op_kind(str(raw_kind or "upsert"))
    payload = dict(op_dict.get("payload") or {}) if isinstance(op_dict.get("payload"), Mapping) else {}

    if op_kind not in VALID_SYNC_OP_KINDS:
        return {"ok": False, "emitted": False, "reason": f"invalid_op_kind:{op_kind}"}

    if entity_type in SABER_CORE_ENTITY_TYPES:
        block_key = str(payload.get("block_key") or entity_id).strip().lower()
        if block_key in SYNC_EXCLUDED_CORE_BLOCKS:
            return {
                "ok": True,
                "emitted": False,
                "skipped": True,
                "reason": f"{block_key}_excluded",
                "entity_id": block_key,
            }
        norm_entity_type = "core_block"
        entity_id = block_key or entity_id
        payload.setdefault("block_key", entity_id)
    elif entity_type in SABER_MEMORY_ENTITY_TYPES:
        norm_entity_type = "memory"
        entity_id = str(payload.get("id") or entity_id).strip()
        if not entity_id:
            return {"ok": False, "emitted": False, "reason": "missing_memory_id"}
        payload.setdefault("id", entity_id)
    else:
        return {"ok": False, "emitted": False, "reason": f"unsupported_entity_type:{entity_type}"}

    raw_state = str(state_dir or "").strip()
    if not raw_state or raw_state == ":memory:":
        return {"ok": True, "emitted": False, "skipped": True, "reason": "no_state_dir"}

    state_path = Path(raw_state)
    eng = sync_engine or _get_or_create_sync_engine(
        state_path,
        origin_node_id=str(op_dict.get("origin_node_id") or ""),
    )
    if eng is None:
        return {"ok": True, "emitted": False, "skipped": True, "reason": "sync_engine_unavailable"}

    effective_op_kind = op_kind
    try:
        from desk import sync_engine as _sync_mod

        valid_engine_kinds = getattr(_sync_mod, "VALID_OP_KINDS", VALID_SYNC_OP_KINDS)
        if effective_op_kind not in valid_engine_kinds:
            payload = {**payload, "sync_op_kind": effective_op_kind}
            effective_op_kind = "upsert"
    except Exception:
        pass

    try:
        recorded = eng.record_local_op(
            norm_entity_type,
            entity_id,
            effective_op_kind,
            payload,
            scope="owner_full",
        )
        return {
            "ok": True,
            "emitted": True,
            "op_kind": op_kind,
            "recorded_op_kind": effective_op_kind,
            "entity_type": norm_entity_type,
            "entity_id": entity_id,
            "sync_result": recorded,
        }
    except Exception as exc:
        logger.debug("emit_local_memory_sync_op skipped for %s/%s: %s", norm_entity_type, entity_id, exc)
        return {"ok": False, "emitted": False, "reason": f"sync_record_failed:{type(exc).__name__}"}


def export_memory_ops_for_store(
    store: Any,
    *,
    since: str = "",
    app_name: str | None = None,
    user_id: str | None = None,
    include_core_blocks: bool = True,
    include_superseded: bool = True,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Export deterministic Local-First memory sync ops, strictly excluding `node_identity` and `charter_notes`."""
    app = str(app_name or store.default_app_name).strip()
    uid = str(user_id or store.default_user_id).strip()
    since_ts = str(since or "").strip()
    lim = max(1, min(int(limit or 500), 2000))
    origin_node = str(getattr(store, "origin_node_id", "") or "")
    ops: list[dict[str, Any]] = []

    if include_core_blocks:
        blocks = store.get_blocks()
        for key, block in blocks.items():
            if key in SYNC_EXCLUDED_CORE_BLOCKS:
                continue
            upd = str(block.get("updated_at") or "")
            if since_ts and upd and upd <= since_ts:
                continue
            ops.append(build_core_block_sync_op(block, op_kind="upsert", origin_node_id=origin_node))

    clauses = ["app_name=?", "user_id=?"]
    params: list[Any] = [app, uid]
    if not include_superseded:
        clauses.append("(superseded_by = '' AND valid_until = '')")
    if since_ts:
        clauses.append("(CASE WHEN updated_at != '' THEN updated_at ELSE created_at END) > ?")
        params.append(since_ts)
    params.append(lim)

    with store._lock:
        with closing(store._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM saber_memories
                WHERE {' AND '.join(clauses)}
                ORDER BY created_at ASC, rowid ASC
                LIMIT ?
                """,
                params,
            ).fetchall()

    for r in rows:
        item = store._memory_row_to_dict(r)
        ops.append(build_memory_sync_op(item, origin_node_id=origin_node))
    return ops[:lim]


def apply_remote_memory_op_to_store(
    store: Any,
    op: Mapping[str, Any],
    *,
    caller_tier: str | None = None,
    source_node_id: str = "",
) -> dict[str, Any]:
    """Idempotently replay one remote sync op into ``CoreMemoryStore`` without triggering outbound echo.

    Enforces:
    - Hard exclusion of ``node_identity`` and ``charter_notes``
    - ``owner_self`` trust tier requirement
    - Unified ``op_kind`` support: ``upsert``, ``insert``, ``patch``, ``tombstone``, ``supersede``
    """
    from .core_memory import MAX_CORE_BLOCK_CHARS, VALID_CORE_MEMORY_BLOCKS

    if not isinstance(op, Mapping):
        return {"ok": False, "applied": False, "reason": "invalid_op_payload"}

    raw_tier = caller_tier if caller_tier is not None else (op.get("caller_tier") or op.get("trust_tier") or "owner_self")
    norm_tier = str(raw_tier or "").strip().lower()
    entity_type = str(op.get("entity_type") or "").strip().lower()
    payload = op.get("payload") if isinstance(op.get("payload"), Mapping) else {}
    raw_kind = (
        op.get("op_kind")
        if op.get("op_kind") is not None
        else (payload.get("sync_op_kind") if isinstance(payload, Mapping) and payload.get("sync_op_kind") else op.get("op_type"))
    )
    op_kind = normalize_op_kind(str(raw_kind or "upsert"))
    if op_kind not in VALID_SYNC_OP_KINDS:
        return {"ok": False, "applied": False, "reason": f"invalid_op_kind:{op_kind}"}

    src_node = str(
        source_node_id or op.get("origin_node_id") or op.get("source_node_id") or ""
    ).strip().lower()

    if entity_type in SABER_CORE_ENTITY_TYPES:
        block_key = str(payload.get("block_key") or op.get("entity_id") or "").strip().lower()
        if block_key in SYNC_EXCLUDED_CORE_BLOCKS:
            return {
                "ok": False,
                "applied": False,
                "skipped": True,
                "reason": f"{block_key}_excluded",
                "entity_id": block_key,
            }
        if block_key not in VALID_CORE_MEMORY_BLOCKS:
            return {"ok": False, "applied": False, "reason": f"unsupported_core_block:{block_key}"}
        if norm_tier not in _OWNER_TIERS:
            return {"ok": False, "applied": False, "reason": f"trust_tier_denied:{norm_tier}"}
        if op_kind == "tombstone":
            return {"ok": False, "applied": False, "reason": "core_block_tombstone_denied", "entity_id": block_key}
        content = str(payload.get("content") or "").strip()
        if not content:
            return {"ok": False, "applied": False, "reason": "empty_block_content"}
        remote_updated = str(payload.get("updated_at") or op.get("updated_at") or "").strip()
        current = store.get_block(block_key)
        local_updated = str(current.get("updated_at") or "").strip()
        if current.get("content") == content[:MAX_CORE_BLOCK_CHARS]:
            return {"ok": True, "applied": False, "skipped": True, "reason": "identical", "entity_id": block_key}
        if local_updated and remote_updated and remote_updated < local_updated:
            return {"ok": True, "applied": False, "skipped": True, "reason": "stale_lww", "entity_id": block_key}
        # Anti-echo: _emit_sync=False prevents re-emitting remote updates back into sync_op_log.
        updated = store.update_block(
            block_key,
            content,
            updated_by=f"sync:{src_node}" if src_node else str(payload.get("updated_by") or "sync"),
            _emit_sync=False,
        )
        return {"ok": True, "applied": True, "entity_type": "core_block", "entity_id": block_key, "block": updated}

    if entity_type in SABER_MEMORY_ENTITY_TYPES:
        if norm_tier not in _OWNER_TIERS:
            return {"ok": False, "applied": False, "reason": f"trust_tier_denied:{norm_tier}"}
        mid = str(payload.get("id") or op.get("entity_id") or "").strip()
        if not mid:
            return {"ok": False, "applied": False, "reason": "missing_memory_id"}
        app = str(payload.get("app_name") or store.default_app_name).strip()
        uid = str(payload.get("user_id") or store.default_user_id).strip()

        if op_kind == "tombstone":
            with store._lock:
                with closing(store._connect()) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        cur = conn.execute(
                            "DELETE FROM saber_memories WHERE id=? AND app_name=? AND user_id=?",
                            (mid, app, uid),
                        )
                        if cur.rowcount > 0:
                            store.remove_indexed_memory(mid, conn=conn)
                        conn.execute("COMMIT")
                        return {
                            "ok": True,
                            "applied": cur.rowcount > 0,
                            "skipped": cur.rowcount == 0,
                            "op_kind": "tombstone",
                            "entity_type": "memory",
                            "entity_id": mid,
                        }
                    except Exception:
                        conn.execute("ROLLBACK")
                        raise

        with store._lock:
            with closing(store._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing = conn.execute(
                        "SELECT * FROM saber_memories WHERE id=?", (mid,)
                    ).fetchone()
                    ex_dict = store._memory_row_to_dict(existing) if existing is not None else None

                    if op_kind == "patch" and ex_dict is not None:
                        content = str(payload.get("content") if "content" in payload else ex_dict["content"]).strip()[:4000]
                        cat = str(payload.get("category") or ex_dict["category"]).strip().lower()
                        tier = infer_memory_tier(cat, str(payload.get("memory_tier") or ex_dict["memory_tier"]))
                        imp = (
                            min(1.0, max(0.0, float(payload["importance"])))
                            if payload.get("importance") is not None
                            else float(ex_dict["importance"])
                        )
                        pinned = 1 if (bool(payload["pinned"]) if "pinned" in payload else ex_dict["pinned"]) else 0
                        access_count = max(int(payload.get("access_count") or 0), ex_dict["access_count"])
                        last_accessed_at = max(str(payload.get("last_accessed_at") or ""), ex_dict["last_accessed_at"])
                        created_at = ex_dict["created_at"]
                        updated_at = str(payload.get("updated_at") or op.get("updated_at") or _utc_now())
                        valid_from = str(payload.get("valid_from") or ex_dict["valid_from"])
                        valid_until = str(payload.get("valid_until") if "valid_until" in payload else ex_dict["valid_until"])
                        superseded_by = str(payload.get("superseded_by") if "superseded_by" in payload else ex_dict["superseded_by"])
                        subject_key = str(payload.get("subject_key") if "subject_key" in payload else ex_dict["subject_key"]).strip().lower()[:128]
                        meta = dict(ex_dict.get("metadata") or {})
                        if isinstance(payload.get("metadata"), Mapping):
                            meta.update(dict(payload["metadata"]))
                        source_run_id = str(payload.get("source_run_id") if "source_run_id" in payload else ex_dict["source_run_id"])
                        c_hash = compute_content_hash(content, cat)
                    else:
                        content = str(payload.get("content") or "").strip()[:4000]
                        if not content:
                            conn.execute("ROLLBACK")
                            return {"ok": False, "applied": False, "reason": "empty_memory_content"}
                        cat = str(payload.get("category") or "experience").strip().lower()
                        tier = infer_memory_tier(cat, str(payload.get("memory_tier") or ""))
                        imp = (
                            min(1.0, max(0.0, float(payload["importance"])))
                            if payload.get("importance") is not None
                            else default_importance_for_category(cat)
                        )
                        pinned = 1 if bool(payload.get("pinned")) else 0
                        access_count = max(0, int(payload.get("access_count") or 0))
                        last_accessed_at = str(payload.get("last_accessed_at") or "")
                        created_at = str(payload.get("created_at") or op.get("updated_at") or _utc_now())
                        updated_at = str(payload.get("updated_at") or op.get("updated_at") or created_at)
                        valid_from = str(payload.get("valid_from") or created_at)
                        valid_until = str(payload.get("valid_until") or "")
                        superseded_by = str(payload.get("superseded_by") or "")
                        subject_key = str(payload.get("subject_key") or "").strip().lower()[:128]
                        c_hash = str(payload.get("content_hash") or compute_content_hash(content, cat))
                        meta = dict(payload.get("metadata") or {}) if isinstance(payload.get("metadata"), Mapping) else {}
                        source_run_id = str(payload.get("source_run_id") or "")

                    if src_node:
                        meta["synced_from_node"] = src_node
                    meta_json = _json_dumps(meta)

                    if ex_dict is not None:
                        if (
                            ex_dict["content_hash"] == c_hash
                            and ex_dict["superseded_by"] == superseded_by
                            and ex_dict["valid_until"] == valid_until
                            and ex_dict["pinned"] == bool(pinned)
                        ):
                            conn.execute("COMMIT")
                            return {
                                "ok": True,
                                "applied": False,
                                "skipped": True,
                                "reason": "identical",
                                "entity_id": mid,
                            }
                        if ex_dict["updated_at"] and updated_at and updated_at < ex_dict["updated_at"]:
                            conn.execute("COMMIT")
                            return {
                                "ok": True,
                                "applied": False,
                                "skipped": True,
                                "reason": "stale_lww",
                                "entity_id": mid,
                            }
                        access_count = max(access_count, ex_dict["access_count"])
                        if ex_dict["last_accessed_at"] > last_accessed_at:
                            last_accessed_at = ex_dict["last_accessed_at"]

                    conn.execute(
                        """
                        INSERT INTO saber_memories (
                            id, app_name, user_id, category, content, source_run_id, metadata_json, created_at,
                            memory_tier, importance, pinned, access_count, last_accessed_at,
                            valid_from, valid_until, superseded_by, subject_key, content_hash, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            category=excluded.category,
                            content=excluded.content,
                            source_run_id=excluded.source_run_id,
                            metadata_json=excluded.metadata_json,
                            memory_tier=excluded.memory_tier,
                            importance=excluded.importance,
                            pinned=excluded.pinned,
                            access_count=MAX(saber_memories.access_count, excluded.access_count),
                            last_accessed_at=MAX(saber_memories.last_accessed_at, excluded.last_accessed_at),
                            valid_from=excluded.valid_from,
                            valid_until=excluded.valid_until,
                            superseded_by=excluded.superseded_by,
                            subject_key=excluded.subject_key,
                            content_hash=excluded.content_hash,
                            updated_at=excluded.updated_at
                        """,
                        (
                            mid,
                            app,
                            uid,
                            cat,
                            content,
                            source_run_id,
                            meta_json,
                            created_at,
                            tier,
                            imp,
                            pinned,
                            access_count,
                            last_accessed_at,
                            valid_from,
                            valid_until,
                            superseded_by,
                            subject_key,
                            c_hash,
                            updated_at,
                        ),
                    )
                    # When a supersede op names prior memory IDs in payload/metadata, mark them superseded too.
                    if op_kind == "supersede":
                        sup_targets: list[str] = []
                        for raw_sup in (
                            payload.get("supersedes_memory_id"),
                            payload.get("old_memory_id"),
                            payload.get("old_id"),
                            payload.get("supersedes"),
                            meta.get("supersedes"),
                        ):
                            if isinstance(raw_sup, str) and raw_sup.strip():
                                if raw_sup.strip() not in sup_targets:
                                    sup_targets.append(raw_sup.strip())
                            elif isinstance(raw_sup, (list, tuple)):
                                for item in raw_sup:
                                    sid = str(item).strip()
                                    if sid and sid not in sup_targets:
                                        sup_targets.append(sid)
                        for old_id in sup_targets:
                            if old_id != mid:
                                conn.execute(
                                    """
                                    UPDATE saber_memories
                                    SET superseded_by=?, valid_until=CASE WHEN valid_until='' THEN ? ELSE valid_until END,
                                        updated_at=MAX(updated_at, ?)
                                    WHERE id=? AND app_name=? AND user_id=?
                                    """,
                                    (mid, updated_at, updated_at, old_id, app, uid),
                                )
                    store.index_memory(
                        mid,
                        app_name=app,
                        user_id=uid,
                        category=cat,
                        content=content,
                        conn=conn,
                    )
                    row = conn.execute("SELECT * FROM saber_memories WHERE id=?", (mid,)).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return {
            "ok": True,
            "applied": True,
            "op_kind": op_kind,
            "entity_type": "memory",
            "entity_id": mid,
            "memory": store._memory_row_to_dict(row),
        }

    return {"ok": False, "applied": False, "reason": f"unsupported_entity_type:{entity_type}"}


def apply_remote_sync_op(
    state_dir: str | Path,
    op_dict: Mapping[str, Any],
    *,
    caller_tier: str | None = None,
    source_node_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Frozen Public API: replay a remote Avalon Sync op directly into `<state_dir>/saber.sqlite`."""
    from .core_memory import CoreMemoryStore

    target_db = Path(db_path) if db_path is not None else (Path(state_dir) / "saber.sqlite")
    store = CoreMemoryStore(
        target_db,
        state_dir=Path(state_dir),
        enable_sync_emit=False,
    )
    return apply_remote_memory_op_to_store(
        store,
        op_dict,
        caller_tier=caller_tier,
        source_node_id=source_node_id,
    )
