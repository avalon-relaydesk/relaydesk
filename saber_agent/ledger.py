"""Persistent zero-token Saber Work Ledger & Reflection Store in ``saber.sqlite``.

STRICT RULE: ZERO ``google.adk`` / ``google.genai`` imports and ZERO top-level OS-only imports.
All SQLite access routes through ``desk.sqlite_compat.configure_connection`` and shares
``saber_agent.core_memory.get_shared_db_lock`` so ``ntfs3``/FUSE stays ``DELETE``-mode safe.

Tables:
- ``saber_work_items``: structured operational state (handoffs, dispatches, reviews, escalations)
- ``saber_work_events``: append-only 0-token audit trail per work item
- ``saber_reflections``: periodic summaries with 0-token ratio, blocker attribution & owner-gated rule drafts
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Any
import uuid

from desk.sqlite_compat import configure_connection
from .core_memory import get_shared_db_lock
from .guardrails import normalize_trust_tier, redact_args_for_audit, redact_text_for_audit

VALID_WORK_STATUSES: frozenset[str] = frozenset(
    {
        "open",
        "in_progress",
        "waiting",
        "pending_review",
        "completed",
        "blocked",
        "escalated",
        "cancelled",
    }
)

ACTIVE_WORK_STATUSES: frozenset[str] = frozenset(
    {
        "open",
        "in_progress",
        "waiting",
        "pending_review",
    }
)

VALID_DELIVERY_STATES: frozenset[str] = frozenset(
    {
        "pending",
        "vault_stored",
        "envelope_dispatched",
        "acked",
        "pending_review",
        "verified",
        "disputed",
        "escalated",
        "failed",
    }
)

_EXTRA_SECRET_RE = re.compile(
    r"("
    r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|\bsk-[A-Za-z0-9_-]{12,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{16,}"
    r"|\bAIza[0-9A-Za-z_-]{20,}"
    r"|\bxox[baprs]-[0-9A-Za-z-]{10,}"
    r"|(?i:\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret[_-]?key|password|passwd|private[_-]?key)\s*[:=]\s*['\"]?[^\s'\",;}{]{6,})"
    r")",
)

_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "auth",
        "authorization",
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "private_key",
        "access_token",
        "refresh_token",
        "cookie",
        "bearer",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_utc(raw: str | None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:14]}"


def sanitize_ledger_text(text: Any, *, max_chars: int = 1000) -> str:
    """Redact credentials, tokens, and private material before persisting into ledger tables."""
    raw = str(text or "")
    redacted = redact_text_for_audit(raw, max_chars=max(max_chars, len(raw) + 16))
    redacted = _EXTRA_SECRET_RE.sub("[REDACTED]", redacted)
    if len(redacted) > max_chars:
        return redacted[: max(0, max_chars - 3)] + "..."
    return redacted


def sanitize_ledger_payload(obj: Any, *, depth: int = 0) -> Any:
    """Recursively sanitize dicts/lists before serializing into SQLite JSON columns."""
    if depth > 4:
        return "[DEPTH_LIMIT]"
    if isinstance(obj, Mapping):
        clean: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _SENSITIVE_KEYS:
                clean[ks] = "[REDACTED]"
            else:
                clean[ks] = sanitize_ledger_payload(v, depth=depth + 1)
        return clean
    if isinstance(obj, (list, tuple)):
        return [sanitize_ledger_payload(item, depth=depth + 1) for item in obj[:40]]
    if isinstance(obj, str):
        return sanitize_ledger_text(obj, max_chars=500)
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return sanitize_ledger_text(str(obj), max_chars=300)


def _json_dumps_safe(obj: Any) -> str:
    safe = sanitize_ledger_payload(obj)
    return json.dumps(safe, ensure_ascii=False, separators=(",", ":"), default=str)


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _normalize_status(value: str, *, default: str = "open") -> str:
    clean = str(value or "").strip().lower()
    if clean in VALID_WORK_STATUSES:
        return clean
    return default


def _normalize_delivery_state(value: str, *, default: str = "pending") -> str:
    clean = str(value or "").strip().lower()
    if clean in VALID_DELIVERY_STATES:
        return clean
    return default


def _clamp_tier(tier: int | None) -> int:
    try:
        val = int(tier if tier is not None else 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(val, 2))


def _clamp_tokens(tokens: int | None) -> int:
    try:
        val = int(tokens if tokens is not None else 0)
    except (TypeError, ValueError):
        return 0
    return max(0, val)


class SaberWorkLedger:
    """Compact persistent operational work ledger & reflection store sharing ``saber.sqlite``."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = get_shared_db_lock(self.db_path)
        self.journal_mode: str = "delete"
        self._init_schema()

    def _connect(self, *, set_journal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        active_mode = configure_connection(
            conn,
            self.db_path,
            timeout_ms=10000,
            set_journal=set_journal,
        )
        if active_mode:
            self.journal_mode = active_mode
        elif str(self.db_path) == ":memory:":
            self.journal_mode = "memory"
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            with closing(self._connect(set_journal=True)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS saber_work_items (
                            item_id TEXT PRIMARY KEY,
                            kind TEXT NOT NULL DEFAULT 'task',
                            thread_id TEXT NOT NULL DEFAULT '',
                            source_actor TEXT NOT NULL DEFAULT '',
                            target_actor TEXT NOT NULL DEFAULT '',
                            title TEXT NOT NULL DEFAULT '',
                            status TEXT NOT NULL DEFAULT 'open',
                            delivery_state TEXT NOT NULL DEFAULT 'pending',
                            blocker_category TEXT NOT NULL DEFAULT '',
                            llm_tier_used INTEGER NOT NULL DEFAULT 0,
                            tokens_actual INTEGER NOT NULL DEFAULT 0,
                            vault_doc_id TEXT NOT NULL DEFAULT '',
                            vault_path TEXT NOT NULL DEFAULT '',
                            mirror_path TEXT NOT NULL DEFAULT '',
                            envelope_id TEXT NOT NULL DEFAULT '',
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_saber_work_items_status_updated
                        ON saber_work_items(status, updated_at DESC)
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_saber_work_items_thread
                        ON saber_work_items(thread_id)
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_saber_work_items_target
                        ON saber_work_items(target_actor, status)
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS saber_work_events (
                            event_id TEXT PRIMARY KEY,
                            item_id TEXT NOT NULL,
                            event_type TEXT NOT NULL,
                            actor TEXT NOT NULL DEFAULT 'saber',
                            detail_json TEXT NOT NULL DEFAULT '{}',
                            llm_tier_used INTEGER NOT NULL DEFAULT 0,
                            tokens_actual INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_saber_work_events_item
                        ON saber_work_events(item_id, created_at ASC)
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS saber_reflections (
                            reflection_id TEXT PRIMARY KEY,
                            period_start TEXT NOT NULL DEFAULT '',
                            period_end TEXT NOT NULL DEFAULT '',
                            total_items INTEGER NOT NULL DEFAULT 0,
                            tier0_items INTEGER NOT NULL DEFAULT 0,
                            tier0_ratio REAL NOT NULL DEFAULT 1.0,
                            tokens_total INTEGER NOT NULL DEFAULT 0,
                            blocker_summary_json TEXT NOT NULL DEFAULT '{}',
                            summary TEXT NOT NULL DEFAULT '',
                            rule_draft TEXT NOT NULL DEFAULT '',
                            approved INTEGER NOT NULL DEFAULT 0,
                            approved_by TEXT NOT NULL DEFAULT '',
                            approved_at TEXT NOT NULL DEFAULT '',
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_saber_reflections_created
                        ON saber_reflections(created_at DESC)
                        """
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "item_id": str(row["item_id"]),
            "kind": str(row["kind"]),
            "thread_id": str(row["thread_id"]),
            "source_actor": str(row["source_actor"]),
            "target_actor": str(row["target_actor"]),
            "title": str(row["title"]),
            "status": str(row["status"]),
            "delivery_state": str(row["delivery_state"]),
            "blocker_category": str(row["blocker_category"]),
            "llm_tier_used": int(row["llm_tier_used"]),
            "tokens_actual": int(row["tokens_actual"]),
            "vault_doc_id": str(row["vault_doc_id"]),
            "vault_path": str(row["vault_path"]),
            "mirror_path": str(row["mirror_path"]),
            "envelope_id": str(row["envelope_id"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": str(row["event_id"]),
            "item_id": str(row["item_id"]),
            "event_type": str(row["event_type"]),
            "actor": str(row["actor"]),
            "detail": _json_loads(row["detail_json"], {}),
            "llm_tier_used": int(row["llm_tier_used"]),
            "tokens_actual": int(row["tokens_actual"]),
            "created_at": str(row["created_at"]),
        }

    @staticmethod
    def _row_to_reflection(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "reflection_id": str(row["reflection_id"]),
            "period_start": str(row["period_start"]),
            "period_end": str(row["period_end"]),
            "total_items": int(row["total_items"]),
            "tier0_items": int(row["tier0_items"]),
            "tier0_ratio": round(float(row["tier0_ratio"]), 4),
            "tokens_total": int(row["tokens_total"]),
            "blocker_summary": _json_loads(row["blocker_summary_json"], {}),
            "summary": str(row["summary"]),
            "rule_draft": str(row["rule_draft"]),
            "approved": int(row["approved"]),
            "approved_bool": bool(int(row["approved"])),
            "approved_by": str(row["approved_by"]),
            "approved_at": str(row["approved_at"]),
            "created_at": str(row["created_at"]),
        }

    def record_work_item(
        self,
        *,
        kind: str = "task",
        thread_id: str = "",
        source_actor: str = "",
        target_actor: str = "",
        title: str = "",
        status: str = "open",
        delivery_state: str = "pending",
        blocker_category: str = "",
        llm_tier_used: int = 0,
        tokens_actual: int = 0,
        vault_doc_id: str = "",
        vault_path: str = "",
        mirror_path: str = "",
        envelope_id: str = "",
        item_id: str = "",
        event_detail: Mapping[str, Any] | None = None,
        created_at: str = "",
        updated_at: str = "",
    ) -> dict[str, Any]:
        """Insert a new structured work item and an initial append-only ``created`` event."""
        now = _utc_now()
        eff_id = sanitize_ledger_text(item_id, max_chars=80).strip() or _new_id("wi")
        eff_created = str(created_at or now).strip() or now
        eff_updated = str(updated_at or eff_created).strip() or eff_created
        eff_kind = sanitize_ledger_text(kind or "task", max_chars=48).strip().lower() or "task"
        eff_status = _normalize_status(status, default="open")
        eff_delivery = _normalize_delivery_state(delivery_state, default="pending")
        eff_tier = _clamp_tier(llm_tier_used)
        eff_tokens = 0 if eff_tier in (0, 2) else _clamp_tokens(tokens_actual)

        row_vals = (
            eff_id,
            eff_kind,
            sanitize_ledger_text(thread_id, max_chars=128).strip(),
            sanitize_ledger_text(source_actor, max_chars=80).strip(),
            sanitize_ledger_text(target_actor, max_chars=80).strip(),
            sanitize_ledger_text(title, max_chars=240).strip(),
            eff_status,
            eff_delivery,
            sanitize_ledger_text(blocker_category, max_chars=64).strip().lower(),
            eff_tier,
            eff_tokens,
            sanitize_ledger_text(vault_doc_id, max_chars=128).strip(),
            sanitize_ledger_text(vault_path, max_chars=400).strip(),
            sanitize_ledger_text(mirror_path, max_chars=400).strip(),
            sanitize_ledger_text(envelope_id, max_chars=128).strip(),
            eff_created,
            eff_updated,
        )

        ev_detail = {
            "kind": eff_kind,
            "status": eff_status,
            "delivery_state": eff_delivery,
            **(dict(event_detail) if isinstance(event_detail, Mapping) else {}),
        }

        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO saber_work_items (
                            item_id, kind, thread_id, source_actor, target_actor, title,
                            status, delivery_state, blocker_category, llm_tier_used, tokens_actual,
                            vault_doc_id, vault_path, mirror_path, envelope_id, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        row_vals,
                    )
                    conn.execute(
                        """
                        INSERT INTO saber_work_events (
                            event_id, item_id, event_type, actor, detail_json,
                            llm_tier_used, tokens_actual, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            _new_id("we"),
                            eff_id,
                            "created",
                            sanitize_ledger_text(source_actor or "saber", max_chars=80).strip() or "saber",
                            _json_dumps_safe(ev_detail),
                            eff_tier,
                            eff_tokens,
                            eff_created,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM saber_work_items WHERE item_id=?", (eff_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_item(row)

    def append_event(
        self,
        item_id: str,
        event_type: str,
        *,
        actor: str = "saber",
        detail: Mapping[str, Any] | None = None,
        llm_tier_used: int = 0,
        tokens_actual: int = 0,
    ) -> dict[str, Any]:
        """Append one sanitized event to ``saber_work_events`` (append-only)."""
        clean_item = str(item_id or "").strip()
        if not clean_item:
            raise ValueError("item_id 不能为空")
        clean_type = sanitize_ledger_text(event_type or "note", max_chars=64).strip().lower() or "note"
        eff_tier = _clamp_tier(llm_tier_used)
        eff_tokens = 0 if eff_tier in (0, 2) else _clamp_tokens(tokens_actual)
        ev_id = _new_id("we")
        now = _utc_now()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO saber_work_events (
                            event_id, item_id, event_type, actor, detail_json,
                            llm_tier_used, tokens_actual, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ev_id,
                            clean_item,
                            clean_type,
                            sanitize_ledger_text(actor or "saber", max_chars=80).strip() or "saber",
                            _json_dumps_safe(dict(detail or {})),
                            eff_tier,
                            eff_tokens,
                            now,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM saber_work_events WHERE event_id=?", (ev_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_event(row)

    def transition_work_item(
        self,
        item_id: str,
        *,
        status: str | None = None,
        delivery_state: str | None = None,
        blocker_category: str | None = None,
        llm_tier_used: int | None = None,
        tokens_actual: int | None = None,
        add_tokens: int = 0,
        vault_doc_id: str | None = None,
        vault_path: str | None = None,
        mirror_path: str | None = None,
        envelope_id: str | None = None,
        actor: str = "saber",
        event_type: str = "status_changed",
        detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update an existing work item and append a corresponding transition event."""
        clean_id = str(item_id or "").strip()
        if not clean_id:
            raise ValueError("item_id 不能为空")
        now = _utc_now()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing = conn.execute(
                        "SELECT * FROM saber_work_items WHERE item_id=?", (clean_id,)
                    ).fetchone()
                    if existing is None:
                        raise KeyError(f"Work item not found: {clean_id}")

                    new_status = _normalize_status(status, default=existing["status"]) if status is not None else str(existing["status"])
                    new_delivery = (
                        _normalize_delivery_state(delivery_state, default=existing["delivery_state"])
                        if delivery_state is not None
                        else str(existing["delivery_state"])
                    )
                    new_blocker = (
                        sanitize_ledger_text(blocker_category, max_chars=64).strip().lower()
                        if blocker_category is not None
                        else str(existing["blocker_category"])
                    )
                    new_tier = (
                        _clamp_tier(llm_tier_used)
                        if llm_tier_used is not None
                        else int(existing["llm_tier_used"])
                    )
                    if tokens_actual is not None:
                        new_tokens = 0 if new_tier in (0, 2) else _clamp_tokens(tokens_actual)
                    else:
                        delta = 0 if new_tier in (0, 2) else _clamp_tokens(add_tokens)
                        new_tokens = int(existing["tokens_actual"]) + delta
                    new_doc = (
                        sanitize_ledger_text(vault_doc_id, max_chars=128).strip()
                        if vault_doc_id is not None
                        else str(existing["vault_doc_id"])
                    )
                    new_vpath = (
                        sanitize_ledger_text(vault_path, max_chars=400).strip()
                        if vault_path is not None
                        else str(existing["vault_path"])
                    )
                    new_mpath = (
                        sanitize_ledger_text(mirror_path, max_chars=400).strip()
                        if mirror_path is not None
                        else str(existing["mirror_path"])
                    )
                    new_env = (
                        sanitize_ledger_text(envelope_id, max_chars=128).strip()
                        if envelope_id is not None
                        else str(existing["envelope_id"])
                    )

                    conn.execute(
                        """
                        UPDATE saber_work_items
                        SET status=?, delivery_state=?, blocker_category=?,
                            llm_tier_used=?, tokens_actual=?,
                            vault_doc_id=?, vault_path=?, mirror_path=?, envelope_id=?,
                            updated_at=?
                        WHERE item_id=?
                        """,
                        (
                            new_status,
                            new_delivery,
                            new_blocker,
                            new_tier,
                            new_tokens,
                            new_doc,
                            new_vpath,
                            new_mpath,
                            new_env,
                            now,
                            clean_id,
                        ),
                    )
                    ev_payload = {
                        "from_status": str(existing["status"]),
                        "to_status": new_status,
                        "from_delivery_state": str(existing["delivery_state"]),
                        "to_delivery_state": new_delivery,
                        **({"blocker_category": new_blocker} if new_blocker else {}),
                        **(dict(detail) if isinstance(detail, Mapping) else {}),
                    }
                    ev_tier = _clamp_tier(llm_tier_used) if llm_tier_used is not None else 0
                    ev_toks = 0 if ev_tier in (0, 2) else _clamp_tokens(add_tokens if add_tokens else (tokens_actual or 0))
                    conn.execute(
                        """
                        INSERT INTO saber_work_events (
                            event_id, item_id, event_type, actor, detail_json,
                            llm_tier_used, tokens_actual, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            _new_id("we"),
                            clean_id,
                            sanitize_ledger_text(event_type or "status_changed", max_chars=64).strip().lower(),
                            sanitize_ledger_text(actor or "saber", max_chars=80).strip() or "saber",
                            _json_dumps_safe(ev_payload),
                            ev_tier,
                            ev_toks,
                            now,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM saber_work_items WHERE item_id=?", (clean_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_item(row)

    def get_work_item(self, item_id: str, *, include_events: bool = True) -> dict[str, Any] | None:
        clean_id = str(item_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT * FROM saber_work_items WHERE item_id=?", (clean_id,)
                ).fetchone()
                if row is None:
                    return None
                item = self._row_to_item(row)
                if include_events:
                    ev_rows = conn.execute(
                        """
                        SELECT * FROM saber_work_events
                        WHERE item_id=?
                        ORDER BY created_at ASC, rowid ASC
                        """,
                        (clean_id,),
                    ).fetchall()
                    item["events"] = [self._row_to_event(r) for r in ev_rows]
                return item

    def list_work_items(
        self,
        *,
        status: str = "",
        delivery_state: str = "",
        kind: str = "",
        thread_id: str = "",
        target_actor: str = "",
        source_actor: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if str(status or "").strip():
            clauses.append("status=?")
            params.append(str(status).strip().lower())
        if str(delivery_state or "").strip():
            clauses.append("delivery_state=?")
            params.append(str(delivery_state).strip().lower())
        if str(kind or "").strip():
            clauses.append("kind=?")
            params.append(str(kind).strip().lower())
        if str(thread_id or "").strip():
            clauses.append("thread_id=?")
            params.append(str(thread_id).strip())
        if str(target_actor or "").strip():
            clauses.append("target_actor=?")
            params.append(str(target_actor).strip())
        if str(source_actor or "").strip():
            clauses.append("source_actor=?")
            params.append(str(source_actor).strip())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        lim = max(1, min(int(limit or 50), 500))
        params.append(lim)
        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    f"""
                    SELECT * FROM saber_work_items
                    {where}
                    ORDER BY updated_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def list_events(self, item_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        clean_id = str(item_id or "").strip()
        if not clean_id:
            return []
        lim = max(1, min(int(limit or 100), 500))
        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM saber_work_events
                    WHERE item_id=?
                    ORDER BY created_at ASC, rowid ASC
                    LIMIT ?
                    """,
                    (clean_id, lim),
                ).fetchall()
        return [self._row_to_event(r) for r in rows]

    def find_stale_or_blocked_items(
        self,
        *,
        timeout_minutes: int = 30,
        now_utc: datetime | None = None,
        limit: int = 50,
    ) -> dict[str, list[dict[str, Any]]]:
        """0-token patrol query returning overdue unacked items and blocked/escalated items."""
        ref_now = now_utc or datetime.now(timezone.utc)
        cutoff = ref_now - timedelta(minutes=max(1, int(timeout_minutes or 30)))
        lim = max(1, min(int(limit or 50), 200))

        overdue: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM saber_work_items
                    WHERE status IN ('open', 'in_progress', 'waiting', 'pending_review', 'blocked', 'escalated')
                    ORDER BY updated_at ASC, rowid ASC
                    LIMIT ?
                    """,
                    (lim * 2,),
                ).fetchall()

        for row in rows:
            item = self._row_to_item(row)
            st = item["status"]
            if st in {"blocked", "escalated"}:
                if len(blocked) < lim:
                    blocked.append(item)
                continue
            updated_dt = _parse_utc(item["updated_at"]) or _parse_utc(item["created_at"])
            if updated_dt is not None and updated_dt <= cutoff:
                age_min = max(1, int((ref_now - updated_dt).total_seconds() // 60))
                if len(overdue) < lim:
                    overdue.append({**item, "age_minutes": age_min})
        return {"overdue_items": overdue, "blocked_items": blocked}

    def summarize_metrics(self) -> dict[str, Any]:
        """Return compact 0-token aggregate counts and Tier-0 ratio for dashboard & reflection."""
        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT status, delivery_state, blocker_category, llm_tier_used, tokens_actual FROM saber_work_items"
                ).fetchall()
        total = len(rows)
        tier0 = 0
        tier1 = 0
        tier2 = 0
        tokens_total = 0
        by_status: dict[str, int] = {}
        blockers: dict[str, int] = {}
        for r in rows:
            st = str(r["status"] or "open")
            by_status[st] = by_status.get(st, 0) + 1
            tier = int(r["llm_tier_used"] or 0)
            if tier == 0:
                tier0 += 1
            elif tier == 1:
                tier1 += 1
            else:
                tier2 += 1
            tokens_total += max(0, int(r["tokens_actual"] or 0))
            bcat = str(r["blocker_category"] or "").strip()
            if bcat:
                blockers[bcat] = blockers.get(bcat, 0) + 1
        tier0_ratio = round((tier0 / total), 4) if total > 0 else 1.0
        return {
            "total_items": total,
            "tier0_items": tier0,
            "tier1_items": tier1,
            "tier2_items": tier2,
            "tier0_ratio": tier0_ratio,
            "tokens_total": tokens_total,
            "by_status": by_status,
            "blocker_summary": blockers,
        }

    def create_reflection(
        self,
        *,
        summary: str = "",
        rule_draft: str = "",
        period_start: str = "",
        period_end: str = "",
        blocker_summary: Mapping[str, Any] | None = None,
        total_items: int | None = None,
        tier0_items: int | None = None,
        tokens_total: int | None = None,
        reflection_id: str = "",
    ) -> dict[str, Any]:
        """Create an unapproved periodic reflection (``approved=0``; NEVER auto-mutates system rules)."""
        now = _utc_now()
        metrics = self.summarize_metrics()
        eff_total = int(metrics["total_items"]) if total_items is None else max(0, int(total_items))
        eff_tier0 = int(metrics["tier0_items"]) if tier0_items is None else max(0, int(tier0_items))
        eff_ratio = round((eff_tier0 / eff_total), 4) if eff_total > 0 else 1.0
        eff_tokens = int(metrics["tokens_total"]) if tokens_total is None else max(0, int(tokens_total))
        eff_blockers = (
            dict(blocker_summary)
            if isinstance(blocker_summary, Mapping)
            else dict(metrics["blocker_summary"])
        )
        eff_summary = sanitize_ledger_text(
            summary
            or (
                f"周期复盘：共处理 {eff_total} 项工作，Tier-0 零消耗占比 {eff_ratio * 100:.1f}%，"
                f"累计真实消耗 {eff_tokens} tokens，阻塞归因 {len(eff_blockers)} 类。"
            ),
            max_chars=1500,
        )
        eff_draft = sanitize_ledger_text(rule_draft, max_chars=2000)
        ref_id = sanitize_ledger_text(reflection_id, max_chars=80).strip() or _new_id("ref")
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO saber_reflections (
                            reflection_id, period_start, period_end, total_items, tier0_items,
                            tier0_ratio, tokens_total, blocker_summary_json, summary, rule_draft,
                            approved, approved_by, approved_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', '', ?)
                        """,
                        (
                            ref_id,
                            sanitize_ledger_text(period_start, max_chars=64).strip(),
                            sanitize_ledger_text(period_end or now, max_chars=64).strip(),
                            eff_total,
                            eff_tier0,
                            eff_ratio,
                            eff_tokens,
                            _json_dumps_safe(eff_blockers),
                            eff_summary,
                            eff_draft,
                            now,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM saber_reflections WHERE reflection_id=?", (ref_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_reflection(row)

    def list_reflections(
        self,
        *,
        approved: bool | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if approved is not None:
            clauses.append("approved=?")
            params.append(1 if approved else 0)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        lim = max(1, min(int(limit or 20), 200))
        params.append(lim)
        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    f"""
                    SELECT * FROM saber_reflections
                    {where}
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
        return [self._row_to_reflection(r) for r in rows]

    def approve_reflection(
        self,
        reflection_id: str,
        *,
        approved_by: str = "owner",
        caller_tier: str = "owner_self",
    ) -> dict[str, Any]:
        """Approve a reflection draft strictly for ``owner`` (``owner_self``); never auto-modifies system rules."""
        eff_tier = normalize_trust_tier(caller_tier, default="untrusted_chat")
        clean_actor = str(approved_by or "").strip()
        if eff_tier != "owner_self" or clean_actor.lower() not in {"owner", "local_owner"}:
            raise PermissionError("反思审批仅限本机机主（owner）执行，已拒绝越权审批")
        clean_id = str(reflection_id or "").strip()
        if not clean_id:
            raise ValueError("reflection_id 不能为空")
        now = _utc_now()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT * FROM saber_reflections WHERE reflection_id=?", (clean_id,)
                    ).fetchone()
                    if row is None:
                        raise KeyError(f"Reflection not found: {clean_id}")
                    if int(row["approved"]) != 1:
                        conn.execute(
                            """
                            UPDATE saber_reflections
                            SET approved=1, approved_by=?, approved_at=?
                            WHERE reflection_id=?
                            """,
                            (sanitize_ledger_text(clean_actor, max_chars=80), now, clean_id),
                        )
                    updated = conn.execute(
                        "SELECT * FROM saber_reflections WHERE reflection_id=?", (clean_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert updated is not None
        return {
            "ok": True,
            "reflection": self._row_to_reflection(updated),
            "auto_applied": False,
            "note": "已由机主批准该复盘草案，系统规则不会自动改写，需按需人工采纳。",
        }


def _resolve_ledger(target: SaberWorkLedger | str | Path) -> SaberWorkLedger:
    if isinstance(target, SaberWorkLedger):
        return target
    return SaberWorkLedger(target)


def record_work_item(target: SaberWorkLedger | str | Path, **kwargs: Any) -> dict[str, Any]:
    return _resolve_ledger(target).record_work_item(**kwargs)


def transition_work_item(
    target: SaberWorkLedger | str | Path, item_id: str, **kwargs: Any
) -> dict[str, Any]:
    return _resolve_ledger(target).transition_work_item(item_id, **kwargs)


def append_event(
    target: SaberWorkLedger | str | Path, item_id: str, event_type: str, **kwargs: Any
) -> dict[str, Any]:
    return _resolve_ledger(target).append_event(item_id, event_type, **kwargs)


def list_work_items(target: SaberWorkLedger | str | Path, **kwargs: Any) -> list[dict[str, Any]]:
    return _resolve_ledger(target).list_work_items(**kwargs)


def create_reflection(target: SaberWorkLedger | str | Path, **kwargs: Any) -> dict[str, Any]:
    return _resolve_ledger(target).create_reflection(**kwargs)


def list_reflections(target: SaberWorkLedger | str | Path, **kwargs: Any) -> list[dict[str, Any]]:
    return _resolve_ledger(target).list_reflections(**kwargs)


def approve_reflection(
    target: SaberWorkLedger | str | Path, reflection_id: str, **kwargs: Any
) -> dict[str, Any]:
    return _resolve_ledger(target).approve_reflection(reflection_id, **kwargs)


__all__ = [
    "ACTIVE_WORK_STATUSES",
    "SaberWorkLedger",
    "VALID_DELIVERY_STATES",
    "VALID_WORK_STATUSES",
    "append_event",
    "approve_reflection",
    "create_reflection",
    "list_reflections",
    "list_work_items",
    "record_work_item",
    "sanitize_ledger_payload",
    "sanitize_ledger_text",
    "transition_work_item",
]
