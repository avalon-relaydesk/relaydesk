"""Avalon v3.6 Phase 1A unified discussion room, bounded AI relay, desktop sessions, and dispatch envelopes.

Provides:
- Idempotent SQLite schema setup & legacy column migrations (`thread_participants`,
  `desktop_sessions`, `dispatch_envelopes`, plus `threads.max_agent_hops` and
  `messages.{actor_node_id, turn_chain_id, hop_count}`).
- Peer-level participant invitation (`actor` and canonical `actor@node_id`).
- Per-thread dynamic AI-to-AI relay budget (`0..8`, default `2`), loop prevention
  via `visited_actors`, 3-second debounce window, zero-token circuit-breaker notice,
  and one-click human chain continuation.
- Local desktop session registry & project-aware session matching (A3-Lite).
- Strictly actor-isolated `DispatchEnvelope` creation, listing, acknowledgement,
  and local SSE broadcast (`envelope.ready`, `thread.participant_added`).
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import parse_qs

from .store import Fault, as_json, is_archived, string, timestamp, uid


DEFAULT_MAX_AGENT_HOPS = 2
MIN_MAX_AGENT_HOPS = 0
MAX_MAX_AGENT_HOPS = 8
RELAY_DEBOUNCE_SECONDS = 3.0

HOP_LIMIT_NOTICE_TEXT = "本轮 AI 接力已达上限，等待人类介入或一键续接"

VALID_CONTEXT_MODES = frozenset({
    "summary_and_vault",
    "summary_only",
    "full_thread",
    "vault_only",
    "recent_only",
})
VALID_ENVELOPE_STATUSES = frozenset({"ready", "pending", "delivered", "acked", "dismissed"})
VALID_CREATE_ENVELOPE_STATUSES = frozenset({"ready", "pending", "delivered"})
VALID_ACK_STATUSES = frozenset({"acked", "dismissed", "delivered"})

ACTOR_RE = re.compile(r"^[a-z][a-z0-9._-]{0,47}$")
NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
CLIENT_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
RESERVED_PARTICIPANTS = frozenset({"relay", "system", "all"})

# Explicit @mention parser supporting `@actor` and `@actor@node_id`, avoiding email false positives
# and trailing sentence punctuation (e.g. `@saber.` or `@muse@linux-hub,`).
MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9._-])@([a-zA-Z](?:[a-zA-Z0-9._-]{0,46}[a-zA-Z0-9_-])?)"
    r"(?:@([a-zA-Z0-9](?:[a-zA-Z0-9._-]{0,46}[a-zA-Z0-9_-])?))?"
)

# Secret / credential guard that permits legitimate local workspace paths & UUIDs.
_SECRET_MATERIAL_RE = re.compile(
    r"(?i)(?:Bearer\s+[A-Za-z0-9_.-]{8,}|sk-[A-Za-z0-9_-]{12,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|tskey-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{20,}"
    r"|-----BEGIN [A-Z ]*(?:PRIVATE KEY|CERTIFICATE)-----[\s\S]*"
    r'|(?:app_secret|access_token|refresh_token|api_key)["\s]*[:=]\s*\S+)'
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS thread_participants (
    thread_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    node_id TEXT NOT NULL DEFAULT '',
    invited_by TEXT NOT NULL DEFAULT '',
    context_mode TEXT NOT NULL DEFAULT 'summary_and_vault',
    joined_at TEXT NOT NULL,
    PRIMARY KEY(thread_id, actor, node_id)
);
CREATE INDEX IF NOT EXISTS tp_actor_idx ON thread_participants(actor, node_id);
CREATE INDEX IF NOT EXISTS tp_thread_joined_idx ON thread_participants(thread_id, joined_at);

CREATE TABLE IF NOT EXISTS desktop_sessions (
    session_key TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    client_type TEXT NOT NULL DEFAULT 'antigravity',
    project_alias TEXT NOT NULL DEFAULT '',
    project_path TEXT NOT NULL DEFAULT '',
    external_project_id TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ds_actor_seen_idx ON desktop_sessions(actor, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS ds_actor_proj_idx ON desktop_sessions(actor, project_alias, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS dispatch_envelopes (
    envelope_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL DEFAULT '',
    from_actor TEXT NOT NULL,
    target_actor TEXT NOT NULL,
    target_node_id TEXT NOT NULL DEFAULT '',
    project_alias TEXT NOT NULL DEFAULT '',
    vault_doc_id TEXT NOT NULL DEFAULT '',
    vault_path TEXT NOT NULL DEFAULT '',
    mirror_path TEXT NOT NULL DEFAULT '',
    summary_160ch TEXT NOT NULL DEFAULT '',
    pull_command TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ready',
    session_key TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    acked_at TEXT
);
CREATE INDEX IF NOT EXISTS de_target_status_idx
    ON dispatch_envelopes(target_actor, status, created_at DESC);
CREATE INDEX IF NOT EXISTS de_thread_idx
    ON dispatch_envelopes(thread_id, created_at DESC);
"""

_THREAD_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("max_agent_hops", "INTEGER NOT NULL DEFAULT 2"),
)

_MESSAGE_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("actor_node_id", "TEXT NOT NULL DEFAULT ''"),
    ("turn_chain_id", "TEXT NOT NULL DEFAULT ''"),
    ("hop_count", "INTEGER NOT NULL DEFAULT 0"),
)

_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple[Any, ...]] = set()


def _discussion_db_key(store) -> tuple[Any, ...] | None:
    raw = str(getattr(store, "db_path", ":memory:"))
    if raw == ":memory:" or raw.startswith("file::memory:"):
        return ("mem", id(store))
    try:
        resolved = Path(raw).resolve()
        st = resolved.stat()
        if st.st_size <= 0:
            return None
        return ("file", str(resolved), int(st.st_dev), int(st.st_ino), int(st.st_ctime_ns))
    except OSError:
        return None


def _apply_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    thread_cols = {r[1] for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
    msg_cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
    missing_thread = [(c, t) for c, t in _THREAD_EXTRA_COLUMNS if c not in thread_cols]
    missing_msg = [(c, t) for c, t in _MESSAGE_EXTRA_COLUMNS if c not in msg_cols]
    if missing_thread or missing_msg:
        started_tx = False
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        try:
            thread_now = {r[1] for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
            for col, col_type in missing_thread:
                if col not in thread_now:
                    conn.execute(f"ALTER TABLE threads ADD COLUMN {col} {col_type}")
            msg_now = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
            for col, col_type in missing_msg:
                if col not in msg_now:
                    conn.execute(f"ALTER TABLE messages ADD COLUMN {col} {col_type}")
            if started_tx:
                conn.execute("COMMIT")
        except BaseException:
            if started_tx and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    conn.execute(
        "CREATE INDEX IF NOT EXISTS messages_thread_chain_idx "
        "ON messages(thread_id, turn_chain_id, hop_count)"
    )


def has_schema_markers(conn: sqlite3.Connection) -> bool:
    """Return True when all v3.6 Phase 1A discussion tables and columns exist."""
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('thread_participants', 'desktop_sessions', 'dispatch_envelopes')"
            ).fetchall()
        }
        if len(tables) < 3:
            return False
        thread_cols = {r[1] for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
        if "max_agent_hops" not in thread_cols:
            return False
        msg_cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
        if not {"actor_node_id", "turn_chain_id", "hop_count"}.issubset(msg_cols):
            return False
        return True
    except sqlite3.Error:
        return False


def setup(store, *, conn: sqlite3.Connection | None = None) -> None:
    """Idempotently initialize v3.6 discussion tables and legacy columns without WAL thrashing."""
    if conn is not None:
        _apply_schema(conn)
        final_key = _discussion_db_key(store)
        if final_key is not None:
            with _INIT_LOCK:
                _INITIALIZED_DBS.add(final_key)
        return

    key = _discussion_db_key(store)
    if key is not None:
        with _INIT_LOCK:
            if key in _INITIALIZED_DBS:
                return
    with _INIT_LOCK:
        key = _discussion_db_key(store)
        if key is not None and key in _INITIALIZED_DBS:
            return
        with closing(store._connect()) as db:
            _apply_schema(db)
        final_key = _discussion_db_key(store)
        if final_key is not None:
            _INITIALIZED_DBS.add(final_key)


def _check_no_secrets(value: str, field: str) -> str:
    if "\x00" in value:
        raise Fault(400, f"字段 {field} 包含非法空字节")
    if value and _SECRET_MATERIAL_RE.search(value):
        raise Fault(400, f"字段 {field} 包含敏感密钥或凭据，已拒绝写入")
    return value


def _clean_text(
    value: Any,
    field: str,
    *,
    required: bool = False,
    limit: int = 500,
    single_line: bool = False,
    allow_paths: bool = False,
) -> str:
    if value is None:
        if required:
            raise Fault(400, f"字段 {field} 不能为空")
        return ""
    if not isinstance(value, str):
        raise Fault(400, f"字段 {field} 须为字符串")
    text = value.strip()
    if single_line:
        text = re.sub(r"[\r\n\t]+", " ", text)
        text = re.sub(r" {2,}", " ", text).strip()
    if required and not text:
        raise Fault(400, f"字段 {field} 不能为空")
    if len(text) > limit:
        raise Fault(400, f"字段 {field} 长度超过上限（{limit}）")
    _check_no_secrets(text, field)
    if not allow_paths and ("\r" in text and single_line):
        raise Fault(400, f"字段 {field} 不能包含换行")
    return text


def _safe_segment(raw: Any, field: str) -> str:
    if not isinstance(raw, str):
        raise Fault(400, f"{field} 格式无效")
    clean = raw.strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean or not SAFE_ID_RE.fullmatch(clean):
        raise Fault(400, f"{field} 格式无效")
    return clean


def _normalize_local_node_id(local_node_id: str | None) -> str:
    return str(local_node_id or "").strip().lower()


def parse_actor_spec(spec: Any, *, local_node_id: str = "") -> tuple[str, str]:
    """Parse `actor` or `actor@node_id` (optional leading `@`) into normalized `(actor, node_id)`.

    When `node_id` matches `local_node_id`, it is normalized to `''` (local node).
    """
    if not isinstance(spec, str) or not spec.strip():
        raise Fault(400, "成员地址不能为空")
    raw = spec.strip()
    if raw.startswith("@"):
        raw = raw[1:].strip()
    if not raw or any(ch.isspace() for ch in raw) or "/" in raw or "\\" in raw or ".." in raw:
        raise Fault(400, "成员地址格式无效，须为 actor 或 actor@node_id")
    if raw.count("@") > 1:
        raise Fault(400, "成员地址最多包含一个 @node_id 后缀")
    if "@" in raw:
        actor_part, _, node_part = raw.partition("@")
        actor_clean = actor_part.strip().lower()
        node_clean = node_part.strip().lower()
        if not ACTOR_RE.fullmatch(actor_clean):
            raise Fault(400, f"成员标识格式无效：{actor_part!r}")
        if not NODE_ID_RE.fullmatch(node_clean):
            raise Fault(400, f"节点标识格式无效：{node_part!r}")
    else:
        actor_clean = raw.lower()
        node_clean = ""
        if not ACTOR_RE.fullmatch(actor_clean):
            raise Fault(400, f"成员标识格式无效：{raw!r}")
    eff_local = _normalize_local_node_id(local_node_id)
    if eff_local and node_clean == eff_local:
        node_clean = ""
    return actor_clean, node_clean


def format_actor_spec(actor: str, node_id: str = "", *, local_node_id: str = "") -> str:
    """Format canonical participant address (`actor` for local, `actor@node_id` for remote)."""
    a = str(actor or "").strip().lower()
    n = str(node_id or "").strip().lower()
    eff_local = _normalize_local_node_id(local_node_id)
    if not n or (eff_local and n == eff_local):
        return a
    return f"{a}@{n}"


def normalize_message_row(row: Any, *, local_node_id: str = "") -> dict[str, Any]:
    """Normalize a `messages` row with 100% backward compatibility for empty legacy columns."""
    data = dict(row)
    raw_node = str(data.get("actor_node_id") or "").strip().lower()
    eff_local = _normalize_local_node_id(local_node_id)
    is_local = (not raw_node) or (bool(eff_local) and raw_node == eff_local)
    data["actor_node_id"] = "" if is_local else raw_node
    data["effective_node_id"] = (eff_local or "local") if is_local else raw_node
    data["is_local_node"] = is_local
    data["turn_chain_id"] = str(data.get("turn_chain_id") or "").strip()
    try:
        data["hop_count"] = max(0, int(data.get("hop_count") or 0))
    except (TypeError, ValueError):
        data["hop_count"] = 0
    return data


def extract_mentions(text: str, *, local_node_id: str = "") -> list[tuple[str, str]]:
    """Extract ordered unique `(actor, node_id)` tuples from explicit `@actor` / `@actor@node_id` mentions."""
    if not isinstance(text, str) or "@" not in text:
        return []
    eff_local = _normalize_local_node_id(local_node_id)
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in MENTION_RE.finditer(text):
        actor_part = match.group(1).lower()
        node_part = (match.group(2) or "").lower()
        if eff_local and node_part == eff_local:
            node_part = ""
        if actor_part in RESERVED_PARTICIPANTS:
            continue
        pair = (actor_part, node_part)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def extract_relay_target(
    text: str,
    identities: dict[str, Any] | None = None,
    *,
    local_node_id: str = "",
) -> tuple[str, str]:
    """Pick the primary explicit `@target` from message text (prefers known actors or remote specs)."""
    mentions = extract_mentions(text, local_node_id=local_node_id)
    if not mentions:
        return "", ""
    if identities:
        for actor_part, node_part in mentions:
            if node_part or actor_part in identities:
                return actor_part, node_part
    return mentions[0]


def _parse_iso_epoch(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _is_owner_actor(store, actor: str) -> bool:
    ident = store.identities.get(actor)
    if not isinstance(ident, dict):
        return False
    return actor == store.owner_id or ident.get("is_owner") is True


def _is_human_actor(store, actor: str) -> bool:
    ident = store.identities.get(actor)
    return isinstance(ident, dict) and ident.get("role") == "user"


def _require_non_restricted_actor(store, conn: sqlite3.Connection, actor: str, *, action_label: str) -> dict[str, Any]:
    identity = store._identity(actor)
    store.require_grant(conn, actor, identity)
    if store.is_collaborator(actor) or identity.get("member_kind") in {"collaborator", "byoa_agent"}:
        raise Fault(403, f"协作者或外部受限成员无权执行{action_label}")
    if identity.get("bound_task") or identity.get("external_task_only"):
        raise Fault(403, f"外部受托身份无权执行{action_label}")
    return identity


def _format_participant_row(row: Any, *, local_node_id: str = "") -> dict[str, Any]:
    raw_node = str(row["node_id"] or "").strip().lower()
    eff_local = _normalize_local_node_id(local_node_id)
    is_local = (not raw_node) or (bool(eff_local) and raw_node == eff_local)
    norm_node = "" if is_local else raw_node
    actor = str(row["actor"] or "").strip().lower()
    return {
        "thread_id": row["thread_id"],
        "actor": actor,
        "node_id": norm_node,
        "effective_node_id": (eff_local or "local") if is_local else norm_node,
        "is_local": is_local,
        "canonical_id": format_actor_spec(actor, norm_node, local_node_id=eff_local),
        "invited_by": row["invited_by"],
        "context_mode": row["context_mode"],
        "joined_at": row["joined_at"],
    }


def _list_participants_in_conn(
    conn: sqlite3.Connection,
    thread: Any,
    clean_tid: str,
    *,
    local_node_id: str = "",
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM thread_participants WHERE thread_id=? ORDER BY joined_at ASC, rowid ASC",
        (clean_tid,),
    ).fetchall()
    items = [_format_participant_row(r, local_node_id=local_node_id) for r in rows]
    creator = str(thread["actor"] or "").strip().lower()
    if creator and not any(p["actor"] == creator and p["node_id"] == "" for p in items):
        items.insert(
            0,
            _format_participant_row(
                {
                    "thread_id": clean_tid,
                    "actor": creator,
                    "node_id": "",
                    "invited_by": creator,
                    "context_mode": "summary_and_vault",
                    "joined_at": thread["created_at"],
                },
                local_node_id=local_node_id,
            ),
        )
    return items


def list_participants(
    store,
    actor: str,
    thread_id: str,
    *,
    local_node_id: str = "",
) -> dict[str, Any]:
    """List participants enrolled in a discussion thread (including legacy creator fallback)."""
    setup(store)
    clean_tid = _safe_segment(thread_id, "thread_id")
    with closing(store._connect()) as conn:
        _require_non_restricted_actor(store, conn, actor, action_label="查看讨论参与者")
        thread = store._thread(conn, actor, clean_tid)
        items = _list_participants_in_conn(conn, thread, clean_tid, local_node_id=local_node_id)
    return {"ok": True, "thread_id": clean_tid, "participants": items}


def invite_participant(
    store,
    actor: str,
    thread_id: str,
    target_spec: str,
    *,
    context_mode: str = "summary_and_vault",
    local_node_id: str = "",
    note: str = "",
    emit_system_message: bool = True,
) -> dict[str, Any]:
    """Invite a local (`actor`) or remote/cloud (`actor@node_id`) member into a discussion thread."""
    setup(store)
    clean_tid = _safe_segment(thread_id, "thread_id")
    mode = _clean_text(context_mode, "context_mode", required=True, limit=48, single_line=True)
    if mode not in VALID_CONTEXT_MODES:
        raise Fault(400, f"context_mode 须属于 {sorted(VALID_CONTEXT_MODES)}")
    clean_note = _clean_text(note, "note", required=False, limit=500, single_line=True)
    target_actor, target_node_id = parse_actor_spec(target_spec, local_node_id=local_node_id)
    if target_actor in RESERVED_PARTICIPANTS:
        raise Fault(400, f"不能邀请系统保留名称：{target_actor}")

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            identity = _require_non_restricted_actor(store, conn, actor, action_label="邀请讨论室成员")
            thread = store._thread(conn, actor, clean_tid)
            is_allowed_caller = _is_owner_actor(store, actor) or (
                identity.get("role") == "agent" and thread["scope"] in identity.get("scopes", ())
            )
            if not is_allowed_caller:
                raise Fault(403, "仅机主或同项目已鉴权 Agent 可邀请讨论室成员")

            if target_node_id == "":
                target_ident = store.identities.get(target_actor)
                if not isinstance(target_ident, dict):
                    raise Fault(
                        404,
                        f"找不到本机成员 {target_actor}；若是跨机或云端成员，请使用 actor@node_id 规范地址",
                    )
                if is_archived(target_ident):
                    raise Fault(403, "目标成员已归档停用，无法邀请加入讨论")
                if store.is_collaborator(target_actor) or target_ident.get("member_kind") in {"collaborator", "byoa_agent"}:
                    raise Fault(403, "不能直接将协作者或受限 BYOA 成员拉入本机讨论帖")
                if thread["scope"] not in target_ident.get("scopes", ()):
                    raise Fault(403, "目标成员无本项目 scope 权限")
                if not (target_ident.get("lan_revision") and target_ident.get("pairing_policy")):
                    store.require_grant(conn, target_actor, target_ident)

            now = timestamp()
            # Ensure thread creator and inviting actor exist in thread_participants for legacy threads.
            creator = str(thread["actor"] or "").strip().lower()
            if creator:
                conn.execute(
                    "INSERT OR IGNORE INTO thread_participants("
                    "thread_id, actor, node_id, invited_by, context_mode, joined_at"
                    ") VALUES (?, ?, '', ?, 'summary_and_vault', ?)",
                    (clean_tid, creator, creator, thread["created_at"]),
                )
            conn.execute(
                "INSERT OR IGNORE INTO thread_participants("
                "thread_id, actor, node_id, invited_by, context_mode, joined_at"
                ") VALUES (?, ?, '', ?, 'summary_and_vault', ?)",
                (clean_tid, actor, actor, now),
            )

            existing = conn.execute(
                "SELECT * FROM thread_participants WHERE thread_id=? AND actor=? AND node_id=?",
                (clean_tid, target_actor, target_node_id),
            ).fetchone()
            already_joined = existing is not None
            if already_joined:
                if existing["context_mode"] != mode:
                    conn.execute(
                        "UPDATE thread_participants SET context_mode=? WHERE thread_id=? AND actor=? AND node_id=?",
                        (mode, clean_tid, target_actor, target_node_id),
                    )
            else:
                conn.execute(
                    "INSERT INTO thread_participants("
                    "thread_id, actor, node_id, invited_by, context_mode, joined_at"
                    ") VALUES (?, ?, ?, ?, ?, ?)",
                    (clean_tid, target_actor, target_node_id, actor, mode, now),
                )

            display_target = format_actor_spec(target_actor, target_node_id, local_node_id=local_node_id)
            message_id: str | None = None
            if emit_system_message and not already_joined:
                sys_text = f"{actor} 邀请 {display_target} 加入讨论（上下文模式：{mode}）。"
                if clean_note:
                    sys_text += f" 备注：{clean_note}"
                message_id = store._message(
                    conn,
                    clean_tid,
                    "system",
                    actor,
                    sys_text,
                    target=display_target,
                    details={
                        "action": "participant_added",
                        "invited_by": actor,
                        "participant_actor": target_actor,
                        "participant_node_id": target_node_id,
                        "target_spec": display_target,
                        "context_mode": mode,
                        **({"note": clean_note} if clean_note else {}),
                    },
                )

            part_row = conn.execute(
                "SELECT * FROM thread_participants WHERE thread_id=? AND actor=? AND node_id=?",
                (clean_tid, target_actor, target_node_id),
            ).fetchone()
            all_rows = conn.execute(
                "SELECT * FROM thread_participants WHERE thread_id=? ORDER BY joined_at ASC, rowid ASC",
                (clean_tid,),
            ).fetchall()
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    participant = _format_participant_row(part_row, local_node_id=local_node_id)
    participants = [_format_participant_row(r, local_node_id=local_node_id) for r in all_rows]
    return {
        "ok": True,
        "thread_id": clean_tid,
        "participant": participant,
        "already_joined": already_joined,
        "message_id": message_id,
        "participants": participants,
    }


def remove_participant(
    store,
    actor: str,
    thread_id: str,
    target_spec: str,
    *,
    local_node_id: str = "",
    emit_system_message: bool = True,
) -> dict[str, Any]:
    """Remove a local (`actor`) or remote/cloud (`actor@node_id`) member from a discussion thread."""
    setup(store)
    clean_tid = _safe_segment(thread_id, "thread_id")
    if not isinstance(target_spec, str) or not target_spec.strip():
        raise Fault(400, "成员地址不能为空")
    raw_stripped = target_spec.strip()
    if raw_stripped.startswith("@"):
        raw_stripped = raw_stripped[1:].strip()
    explicit_node = "@" in raw_stripped
    target_actor, target_node_id = parse_actor_spec(target_spec, local_node_id=local_node_id)
    eff_local = _normalize_local_node_id(local_node_id)
    is_explicit_local = explicit_node and (
        target_node_id == "" or (not eff_local and target_node_id == "local")
    )

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _require_non_restricted_actor(store, conn, actor, action_label="移出讨论室成员")
            thread = store._thread(conn, actor, clean_tid)
            creator = str(thread["actor"] or "").strip().lower()
            owner_id = str(getattr(store, "owner_id", "") or "").strip().lower()
            caller_norm = str(actor or "").strip().lower()
            is_owner_or_creator = _is_owner_actor(store, actor) or (bool(creator) and caller_norm == creator)
            is_self_candidate = target_actor == caller_norm and (not explicit_node or is_explicit_local)

            if not (is_owner_or_creator or is_self_candidate):
                raise Fault(403, "仅机主、讨论帖发起人或目标成员本人可移出讨论室成员")

            def _is_protected(actor_val: str, node_val: str) -> bool:
                a_norm = str(actor_val or "").strip().lower()
                n_norm = str(node_val or "").strip().lower()
                is_local_row = (
                    (not n_norm)
                    or (bool(eff_local) and n_norm == eff_local)
                    or (not eff_local and n_norm == "local")
                )
                if not is_local_row:
                    return False
                return a_norm == owner_id or _is_owner_actor(store, a_norm) or (bool(creator) and a_norm == creator)

            matched_row: sqlite3.Row | None = None
            if explicit_node:
                if _is_protected(target_actor, "" if is_explicit_local else target_node_id):
                    raise Fault(400, "不能移出机主或讨论帖发起人")
                if is_explicit_local:
                    local_alias = eff_local or "local"
                    matched_row = conn.execute(
                        "SELECT * FROM thread_participants WHERE thread_id=? AND actor=? AND node_id IN ('', ?) "
                        "ORDER BY CASE WHEN node_id='' THEN 0 ELSE 1 END LIMIT 1",
                        (clean_tid, target_actor, local_alias),
                    ).fetchone()
                else:
                    matched_row = conn.execute(
                        "SELECT * FROM thread_participants WHERE thread_id=? AND actor=? AND node_id=?",
                        (clean_tid, target_actor, target_node_id),
                    ).fetchone()
            else:
                cand_rows = conn.execute(
                    "SELECT * FROM thread_participants WHERE thread_id=? AND actor=? ORDER BY joined_at ASC, rowid ASC",
                    (clean_tid, target_actor),
                ).fetchall()
                if len(cand_rows) > 1:
                    from .member_registry import DisambiguationFault

                    cands: list[str] = []
                    for r in cand_rows:
                        r_actor = str(r["actor"] or "").strip().lower()
                        r_node = str(r["node_id"] or "").strip().lower()
                        if not r_node:
                            cands.append(f"{r_actor}@{eff_local or 'local'}")
                        else:
                            cands.append(f"{r_actor}@{r_node}")
                    raise DisambiguationFault(
                        f"成员 {target_actor} 在本帖对应多个节点，请指定完整地址（actor@node_id）后再移出",
                        actor_id=target_actor,
                        candidates=cands,
                    )
                if len(cand_rows) == 1:
                    row_only = cand_rows[0]
                    if _is_protected(row_only["actor"], row_only["node_id"]):
                        raise Fault(400, "不能移出机主或讨论帖发起人")
                    row_node = str(row_only["node_id"] or "").strip().lower()
                    row_is_local = (
                        (not row_node)
                        or (bool(eff_local) and row_node == eff_local)
                        or (not eff_local and row_node == "local")
                    )
                    if not is_owner_or_creator and not row_is_local:
                        raise Fault(403, "仅机主或讨论帖发起人可移出远端成员")
                    matched_row = row_only
                else:
                    if _is_protected(target_actor, ""):
                        raise Fault(400, "不能移出机主或讨论帖发起人")

            if matched_row is None:
                participants = _list_participants_in_conn(conn, thread, clean_tid, local_node_id=local_node_id)
                conn.execute("COMMIT")
                return {
                    "ok": True,
                    "removed": False,
                    "thread_id": clean_tid,
                    "participants": participants,
                }

            matched_actor = str(matched_row["actor"] or "").strip().lower()
            matched_node = str(matched_row["node_id"] or "").strip().lower()
            if _is_protected(matched_actor, matched_node):
                raise Fault(400, "不能移出机主或讨论帖发起人")

            conn.execute(
                "DELETE FROM thread_participants WHERE thread_id=? AND actor=? AND node_id=?",
                (clean_tid, matched_row["actor"], matched_row["node_id"]),
            )
            removed_participant = _format_participant_row(matched_row, local_node_id=local_node_id)
            display_target = format_actor_spec(matched_actor, matched_node, local_node_id=local_node_id)
            message_id: str | None = None
            if emit_system_message:
                sys_text = f"{actor} 将 {display_target} 移出讨论。"
                message_id = store._message(
                    conn,
                    clean_tid,
                    "system",
                    actor,
                    sys_text,
                    target=display_target,
                    details={
                        "action": "participant_removed",
                        "removed_by": actor,
                        "participant_actor": matched_actor,
                        "participant_node_id": matched_node,
                        "target_spec": display_target,
                    },
                )

            participants = _list_participants_in_conn(conn, thread, clean_tid, local_node_id=local_node_id)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    return {
        "ok": True,
        "removed": True,
        "thread_id": clean_tid,
        "removed_participant": removed_participant,
        "message_id": message_id,
        "participants": participants,
    }


def _latest_chain_row(
    conn: sqlite3.Connection,
    thread_id: str,
    *,
    before_rowid: int | None = None,
) -> sqlite3.Row | None:
    if before_rowid is not None:
        return conn.execute(
            "SELECT rowid, id, actor, target, kind, at, details, actor_node_id, turn_chain_id, hop_count "
            "FROM messages WHERE thread_id=? AND turn_chain_id != '' AND rowid < ? "
            "ORDER BY rowid DESC LIMIT 1",
            (thread_id, before_rowid),
        ).fetchone()
    return conn.execute(
        "SELECT rowid, id, actor, target, kind, at, details, actor_node_id, turn_chain_id, hop_count "
        "FROM messages WHERE thread_id=? AND turn_chain_id != '' "
        "ORDER BY rowid DESC LIMIT 1",
        (thread_id,),
    ).fetchone()


def update_thread_settings(
    store,
    actor: str,
    thread_id: str,
    *,
    max_agent_hops: int | None = None,
    reset_turn_chain: bool = False,
) -> dict[str, Any]:
    """Dynamically adjust per-thread `max_agent_hops` (0..8) and/or reset current AI relay chain."""
    setup(store)
    clean_tid = _safe_segment(thread_id, "thread_id")
    if max_agent_hops is not None:
        if type(max_agent_hops) is not int or not (MIN_MAX_AGENT_HOPS <= max_agent_hops <= MAX_MAX_AGENT_HOPS):
            raise Fault(
                400,
                f"max_agent_hops 须为 {MIN_MAX_AGENT_HOPS} 至 {MAX_MAX_AGENT_HOPS} 之间的整数",
            )
    if type(reset_turn_chain) is not bool:
        raise Fault(400, "reset_turn_chain 须为布尔值")

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            identity = _require_non_restricted_actor(store, conn, actor, action_label="调整讨论帖设置")
            thread = store._thread(conn, actor, clean_tid)
            if identity.get("role") != "user" or (identity.get("is_owner") is False and actor != store.owner_id):
                raise Fault(403, "仅机主人类成员可调整 AI 接力上限或续接清零跳数")

            now = timestamp()
            eff_max_hops = int(thread["max_agent_hops"] if thread["max_agent_hops"] is not None else DEFAULT_MAX_AGENT_HOPS)
            if max_agent_hops is not None:
                eff_max_hops = max_agent_hops
                conn.execute(
                    "UPDATE threads SET max_agent_hops=?, updated_at=? WHERE id=?",
                    (eff_max_hops, now, clean_tid),
                )

            reset_msg_id: str | None = None
            if reset_turn_chain:
                new_chain_id = f"chain-{uid()}"
                reset_msg_id = store._message(
                    conn,
                    clean_tid,
                    "system",
                    actor,
                    "人类已一键续接，当前轮次 AI 接力跳数已清零。",
                    details={
                        "action": "turn_chain_reset",
                        "reset_by": actor,
                        "turn_chain_id": new_chain_id,
                        "hop_count": 0,
                        "max_agent_hops": eff_max_hops,
                    },
                    actor_node_id="",
                    turn_chain_id=new_chain_id,
                    hop_count=0,
                )
                active_chain_id = new_chain_id
                active_hop_count = 0
            else:
                latest = _latest_chain_row(conn, clean_tid)
                active_chain_id = str(latest["turn_chain_id"]) if latest is not None else ""
                if active_chain_id:
                    hop_row = conn.execute(
                        "SELECT MAX(hop_count) FROM messages WHERE thread_id=? AND turn_chain_id=?",
                        (clean_tid, active_chain_id),
                    ).fetchone()
                    active_hop_count = int(hop_row[0] or 0) if hop_row else 0
                else:
                    active_hop_count = 0

            updated_row = conn.execute(
                "SELECT updated_at, max_agent_hops FROM threads WHERE id=?",
                (clean_tid,),
            ).fetchone()
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    return {
        "ok": True,
        "thread_id": clean_tid,
        "max_agent_hops": int(updated_row["max_agent_hops"]),
        "reset_turn_chain": bool(reset_turn_chain),
        "turn_chain_id": active_chain_id,
        "hop_count": active_hop_count,
        "message_id": reset_msg_id,
        "updated_at": updated_row["updated_at"],
    }


def continue_thread_chain(store, actor: str, thread_id: str) -> dict[str, Any]:
    """One-click human continuation: mint a fresh `turn_chain_id` and reset `hop_count` to 0."""
    res = update_thread_settings(store, actor, thread_id, reset_turn_chain=True)
    return {
        "ok": True,
        "thread_id": res["thread_id"],
        "continued_by": actor,
        "turn_chain_id": res["turn_chain_id"],
        "hop_count": 0,
        "max_agent_hops": res["max_agent_hops"],
        "message_id": res["message_id"],
        "updated_at": res["updated_at"],
    }


def emit_hop_limit_notice(
    store,
    thread_id: str,
    *,
    turn_chain_id: str = "",
    hop_count: int = 0,
    max_agent_hops: int = DEFAULT_MAX_AGENT_HOPS,
    sender_actor: str = "",
    target_spec: str = "",
) -> dict[str, Any]:
    """Write a zero-token system notice when the thread's AI relay hop budget is exhausted."""
    setup(store)
    clean_tid = _safe_segment(thread_id, "thread_id")
    clean_chain = str(turn_chain_id or "").strip()
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            trow = conn.execute("SELECT id FROM threads WHERE id=?", (clean_tid,)).fetchone()
            if trow is None:
                raise Fault(404, "找不到讨论帖")
            if clean_chain:
                existing_rows = conn.execute(
                    "SELECT id, details FROM messages WHERE thread_id=? AND turn_chain_id=? AND kind='system'",
                    (clean_tid, clean_chain),
                ).fetchall()
                for er in existing_rows:
                    try:
                        det = json.loads(er["details"] or "{}")
                    except ValueError:
                        det = {}
                    if isinstance(det, dict) and det.get("action") == "hop_limit_reached":
                        conn.execute("COMMIT")
                        return {
                            "ok": True,
                            "thread_id": clean_tid,
                            "message_id": er["id"],
                            "already_notified": True,
                            "zero_token": True,
                            "text": HOP_LIMIT_NOTICE_TEXT,
                        }
            msg_id = store._message(
                conn,
                clean_tid,
                "system",
                "relay",
                HOP_LIMIT_NOTICE_TEXT,
                details={
                    "action": "hop_limit_reached",
                    "zero_token": True,
                    "turn_chain_id": clean_chain,
                    "hop_count": int(hop_count),
                    "max_agent_hops": int(max_agent_hops),
                    "sender_actor": str(sender_actor or ""),
                    "target_spec": str(target_spec or ""),
                },
                actor_node_id="",
                turn_chain_id=clean_chain,
                hop_count=int(hop_count),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return {
        "ok": True,
        "thread_id": clean_tid,
        "message_id": msg_id,
        "already_notified": False,
        "zero_token": True,
        "text": HOP_LIMIT_NOTICE_TEXT,
    }


def resolve_message_chain_meta(
    store,
    conn: sqlite3.Connection,
    thread_id: str,
    actor: str,
    text: str,
    *,
    target: str | None = None,
    actor_node_id: str = "",
    local_node_id: str = "",
) -> dict[str, Any]:
    """Compute `(actor_node_id, turn_chain_id, hop_count)` for an incoming `POST /messages` write."""
    eff_local = _normalize_local_node_id(local_node_id)
    clean_node = str(actor_node_id or "").strip().lower()
    if eff_local and clean_node == eff_local:
        clean_node = ""

    if _is_human_actor(store, actor):
        return {
            "actor_node_id": clean_node,
            "turn_chain_id": f"chain-{uid()}",
            "hop_count": 0,
        }

    latest = _latest_chain_row(conn, thread_id)
    if latest is None:
        active_chain_id = f"chain-{uid()}"
        prev_hop = 0
    else:
        active_chain_id = str(latest["turn_chain_id"])
        hop_row = conn.execute(
            "SELECT MAX(hop_count) FROM messages WHERE thread_id=? AND turn_chain_id=?",
            (thread_id, active_chain_id),
        ).fetchone()
        prev_hop = int(hop_row[0] or 0) if hop_row else 0

    if target and str(target).strip():
        try:
            target_actor, target_node_id = parse_actor_spec(str(target), local_node_id=eff_local)
        except Fault:
            target_actor, target_node_id = "", ""
    else:
        target_actor, target_node_id = extract_relay_target(text, store.identities, local_node_id=eff_local)

    is_target_human = bool(target_actor and not target_node_id and _is_human_actor(store, target_actor))
    next_hop = prev_hop + 1 if (target_actor and not is_target_human) else prev_hop
    return {
        "actor_node_id": clean_node,
        "turn_chain_id": active_chain_id,
        "hop_count": next_hop,
    }


def record_relay_message(
    store,
    thread_id: str,
    actor: str,
    text: str,
    *,
    target: str | None = None,
    kind: str = "chat",
    actor_node_id: str = "",
    turn_chain_id: str = "",
    hop_count: int | None = None,
    at: float | str | None = None,
    details: dict[str, Any] | None = None,
    local_node_id: str = "",
) -> dict[str, Any]:
    """Persist a thread message with explicit chain metadata and optional deterministic timestamp."""
    setup(store)
    clean_tid = _safe_segment(thread_id, "thread_id")
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            trow = conn.execute("SELECT id FROM threads WHERE id=?", (clean_tid,)).fetchone()
            if trow is None:
                raise Fault(404, "找不到讨论帖")
            if not turn_chain_id or hop_count is None:
                auto_meta = resolve_message_chain_meta(
                    store,
                    conn,
                    clean_tid,
                    actor,
                    text,
                    target=target,
                    actor_node_id=actor_node_id,
                    local_node_id=local_node_id,
                )
                eff_node = auto_meta["actor_node_id"]
                eff_chain = turn_chain_id or auto_meta["turn_chain_id"]
                eff_hop = auto_meta["hop_count"] if hop_count is None else int(hop_count)
            else:
                eff_local = _normalize_local_node_id(local_node_id)
                eff_node = str(actor_node_id or "").strip().lower()
                if eff_local and eff_node == eff_local:
                    eff_node = ""
                eff_chain = str(turn_chain_id).strip()
                eff_hop = max(0, int(hop_count))

            eff_at = (
                timestamp(at)
                if isinstance(at, (int, float)) and not isinstance(at, bool)
                else (str(at).strip() if isinstance(at, str) and at.strip() else timestamp())
            )
            msg_id = uid()
            clean_details = dict(details) if isinstance(details, dict) else {}
            conn.execute(
                "INSERT INTO messages("
                "id, thread_id, task_id, parent_id, actor, target, kind, text, at, details, "
                "actor_node_id, turn_chain_id, hop_count"
                ") VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    msg_id,
                    clean_tid,
                    actor,
                    target,
                    kind,
                    text,
                    eff_at,
                    as_json(clean_details),
                    eff_node,
                    eff_chain,
                    eff_hop,
                ),
            )
            conn.execute("UPDATE threads SET updated_at=? WHERE id=?", (eff_at, clean_tid))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return {
        "id": msg_id,
        "thread_id": clean_tid,
        "actor": actor,
        "actor_node_id": eff_node,
        "target": target,
        "turn_chain_id": eff_chain,
        "hop_count": eff_hop,
        "at": eff_at,
    }


def evaluate_ai_relay_budget(
    store,
    thread_id: str,
    sender_actor: str,
    text: str,
    *,
    target: str = "",
    now: float | None = None,
    sender_node_id: str = "",
    local_node_id: str = "",
    message_id: str | None = None,
    emit_limit_notice: bool = False,
) -> dict[str, Any]:
    """Evaluate bounded AI-to-AI `@mention` relay eligibility on a thread.

    Rules:
    - Human turn (`role == 'user'`) always mints a fresh `turn_chain_id` with `hop_count = 0`.
    - AI turn requires an explicit `@target` (`@actor` or `@actor@node_id`, or `target` argument),
      must not target a human for AI-relay, must not revisit any actor already visited in the
      active `turn_chain_id` (cycle prevention), must satisfy `next_hop <= max_agent_hops`,
      and must respect the 3-second debounce window after the previous AI relay hop.
    """
    setup(store)
    clean_tid = _safe_segment(thread_id, "thread_id")
    eff_local = _normalize_local_node_id(local_node_id)
    now_epoch = time.time() if now is None else float(now)

    # Allow sender_actor to be passed as `actor` or `actor@node_id`.
    if "@" in str(sender_actor or ""):
        parsed_sender, parsed_snode = parse_actor_spec(sender_actor, local_node_id=eff_local)
        eff_sender_actor = parsed_sender
        eff_sender_node = str(sender_node_id or "").strip().lower() or parsed_snode
    else:
        eff_sender_actor = str(sender_actor or "").strip().lower()
        eff_sender_node = str(sender_node_id or "").strip().lower()
    if eff_local and eff_sender_node == eff_local:
        eff_sender_node = ""
    sender_spec = format_actor_spec(eff_sender_actor, eff_sender_node, local_node_id=eff_local)

    if target and str(target).strip():
        target_actor, target_node_id = parse_actor_spec(target, local_node_id=eff_local)
    else:
        target_actor, target_node_id = extract_relay_target(text, store.identities, local_node_id=eff_local)
    target_spec = format_actor_spec(target_actor, target_node_id, local_node_id=eff_local) if target_actor else ""

    with closing(store._connect()) as conn:
        thread = conn.execute("SELECT * FROM threads WHERE id=?", (clean_tid,)).fetchone()
        if thread is None:
            raise Fault(404, "找不到讨论帖")
        max_agent_hops = int(
            thread["max_agent_hops"] if thread["max_agent_hops"] is not None else DEFAULT_MAX_AGENT_HOPS
        )

        # Human sender resets chain unconditionally.
        if not eff_sender_node and _is_human_actor(store, eff_sender_actor):
            new_chain_id = f"chain-{uid()}"
            return {
                "allowed": True,
                "reason": "human_turn",
                "is_human": True,
                "thread_id": clean_tid,
                "sender_actor": eff_sender_actor,
                "sender_node_id": "",
                "sender_spec": sender_spec,
                "target": target_spec,
                "target_actor": target_actor,
                "target_node_id": target_node_id,
                "turn_chain_id": new_chain_id,
                "current_hop": 0,
                "next_hop": 0,
                "max_agent_hops": max_agent_hops,
                "remaining_hops": max_agent_hops,
                "visited_actors": [],
                "debounced": False,
                "retry_after_seconds": 0.0,
            }

        before_rowid: int | None = None
        if message_id:
            mrow = conn.execute(
                "SELECT rowid FROM messages WHERE id=? AND thread_id=?",
                (message_id, clean_tid),
            ).fetchone()
            if mrow is not None:
                before_rowid = int(mrow["rowid"])

        latest = _latest_chain_row(conn, clean_tid, before_rowid=before_rowid)
        if latest is None:
            active_chain_id = f"chain-{uid()}"
            chain_rows: list[sqlite3.Row] = []
        else:
            active_chain_id = str(latest["turn_chain_id"])
            if before_rowid is not None:
                chain_rows = conn.execute(
                    "SELECT rowid, id, actor, target, kind, text, at, details, actor_node_id, turn_chain_id, hop_count "
                    "FROM messages WHERE thread_id=? AND turn_chain_id=? AND rowid < ? ORDER BY rowid ASC",
                    (clean_tid, active_chain_id, before_rowid),
                ).fetchall()
            else:
                chain_rows = conn.execute(
                    "SELECT rowid, id, actor, target, kind, text, at, details, actor_node_id, turn_chain_id, hop_count "
                    "FROM messages WHERE thread_id=? AND turn_chain_id=? ORDER BY rowid ASC",
                    (clean_tid, active_chain_id),
                ).fetchall()

    current_hop = 0
    visited_actors: list[str] = []
    visited_set: set[str] = set()
    prior_edges: set[tuple[str, str]] = set()
    last_ai_hop_epoch: float | None = None

    for row in chain_rows:
        norm = normalize_message_row(row, local_node_id=eff_local)
        row_hop = norm["hop_count"]
        if row_hop > current_hop:
            current_hop = row_hop
        if norm["kind"] == "system":
            continue
        row_actor = str(norm["actor"] or "").strip().lower()
        row_node = norm["actor_node_id"]
        if not row_node and _is_human_actor(store, row_actor):
            continue
        if row_hop >= 1:
            row_sender_spec = format_actor_spec(row_actor, row_node, local_node_id=eff_local)
            if row_sender_spec and row_sender_spec not in visited_set:
                visited_set.add(row_sender_spec)
                visited_actors.append(row_sender_spec)
            # Track prior relay target edge for duplicate-edge guard.
            raw_t = str(norm.get("target") or "").strip()
            if raw_t:
                try:
                    t_a, t_n = parse_actor_spec(raw_t, local_node_id=eff_local)
                    prior_edges.add((row_sender_spec, format_actor_spec(t_a, t_n, local_node_id=eff_local)))
                except Fault:
                    pass
            else:
                t_a, t_n = extract_relay_target(str(norm.get("text") or ""), store.identities, local_node_id=eff_local)
                if t_a:
                    prior_edges.add((row_sender_spec, format_actor_spec(t_a, t_n, local_node_id=eff_local)))
            row_epoch = _parse_iso_epoch(norm.get("at"))
            if row_epoch is not None and (last_ai_hop_epoch is None or row_epoch > last_ai_hop_epoch):
                last_ai_hop_epoch = row_epoch

    visited_with_sender = list(visited_actors)
    if sender_spec and sender_spec not in visited_set:
        visited_with_sender.append(sender_spec)

    base: dict[str, Any] = {
        "is_human": False,
        "thread_id": clean_tid,
        "sender_actor": eff_sender_actor,
        "sender_node_id": eff_sender_node,
        "sender_spec": sender_spec,
        "target": target_spec,
        "target_actor": target_actor,
        "target_node_id": target_node_id,
        "turn_chain_id": active_chain_id,
        "current_hop": current_hop,
        "max_agent_hops": max_agent_hops,
        "visited_actors": visited_with_sender,
        "debounced": False,
        "retry_after_seconds": 0.0,
    }

    if not target_actor:
        return base | {
            "allowed": False,
            "reason": "no_explicit_target",
            "next_hop": current_hop,
            "remaining_hops": max(0, max_agent_hops - current_hop),
        }

    if not target_node_id and _is_human_actor(store, target_actor):
        return base | {
            "allowed": False,
            "reason": "target_is_human",
            "next_hop": current_hop,
            "remaining_hops": max(0, max_agent_hops - current_hop),
        }

    next_hop = current_hop + 1

    # 1. Cycle / loop guard (`visited_actors` & self-mention & repeated directed edge).
    if target_spec == sender_spec or target_spec in visited_set or (sender_spec, target_spec) in prior_edges:
        return base | {
            "allowed": False,
            "reason": "loop_detected",
            "next_hop": next_hop,
            "remaining_hops": max(0, max_agent_hops - current_hop),
        }

    # 2. Hop budget guard (`max_agent_hops`, including `0` = auto-relay disabled).
    if next_hop > max_agent_hops:
        out = base | {
            "allowed": False,
            "reason": "hop_limit_reached",
            "relay_disabled": max_agent_hops == 0,
            "next_hop": next_hop,
            "remaining_hops": 0,
            "limit_notice_text": HOP_LIMIT_NOTICE_TEXT,
        }
        if emit_limit_notice:
            notice = emit_hop_limit_notice(
                store,
                clean_tid,
                turn_chain_id=active_chain_id,
                hop_count=current_hop,
                max_agent_hops=max_agent_hops,
                sender_actor=sender_spec,
                target_spec=target_spec,
            )
            out["notice_message_id"] = notice["message_id"]
        return out

    # 3. 3-second debounce window against rapid consecutive AI relays.
    if last_ai_hop_epoch is not None:
        elapsed = now_epoch - last_ai_hop_epoch
        if elapsed < RELAY_DEBOUNCE_SECONDS:
            retry_after = round(max(0.0, RELAY_DEBOUNCE_SECONDS - max(0.0, elapsed)), 3)
            return base | {
                "allowed": False,
                "reason": "debounced",
                "debounced": True,
                "retry_after_seconds": retry_after,
                "next_hop": next_hop,
                "remaining_hops": max(0, max_agent_hops - current_hop),
            }

    return base | {
        "allowed": True,
        "reason": "ok",
        "next_hop": next_hop,
        "remaining_hops": max(0, max_agent_hops - next_hop),
    }


# ---------------------------------------------------------------------------
# Desktop Session Registry & Project Matching (A3-Lite)
# ---------------------------------------------------------------------------

def _normalize_fs_path(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    while text.endswith("/") and len(text) > 1 and not (len(text) == 3 and text[1] == ":"):
        text = text[:-1]
    return text.lower()


def _derive_project_alias(project_alias: str, project_path: str) -> str:
    alias = str(project_alias or "").strip()
    if alias:
        return alias[:80]
    norm = str(project_path or "").strip().replace("\\", "/").rstrip("/")
    if not norm:
        return ""
    name = Path(norm).name.strip()
    return name[:80] if name else ""


def register_desktop_session(
    store,
    actor: str,
    *,
    session_key: str = "",
    client_type: str = "antigravity",
    project_alias: str = "",
    project_path: str = "",
    external_project_id: str = "",
    conversation_id: str = "",
    title: str = "",
    now: str | None = None,
) -> dict[str, Any]:
    """Register or heartbeat a local desktop IDE/Agent session in `desktop_sessions`."""
    setup(store)
    clean_client = _clean_text(client_type or "antigravity", "client_type", required=True, limit=48, single_line=True).lower()
    if not CLIENT_TYPE_RE.fullmatch(clean_client):
        raise Fault(400, "client_type 格式无效")
    clean_path = _clean_text(project_path, "project_path", required=False, limit=500, single_line=True, allow_paths=True)
    clean_alias = _clean_text(
        _derive_project_alias(project_alias, clean_path),
        "project_alias",
        required=False,
        limit=80,
        single_line=True,
    )
    clean_ext_proj = _clean_text(external_project_id, "external_project_id", required=False, limit=128, single_line=True)
    clean_conv = _clean_text(conversation_id, "conversation_id", required=False, limit=128, single_line=True)
    clean_title = _clean_text(title, "title", required=False, limit=200, single_line=True)
    clean_key = _clean_text(session_key, "session_key", required=False, limit=160, single_line=True)
    if not clean_key:
        basis = clean_conv or clean_alias or clean_ext_proj or uid()[:12]
        clean_key = f"{actor}:{clean_client}:{basis}"[:160]

    ts = str(now).strip() if isinstance(now, str) and now.strip() else timestamp()
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _require_non_restricted_actor(store, conn, actor, action_label="注册本机桌面会话")
            existing = conn.execute(
                "SELECT actor FROM desktop_sessions WHERE session_key=?",
                (clean_key,),
            ).fetchone()
            if existing is not None and existing["actor"] != actor and not _is_owner_actor(store, actor):
                raise Fault(403, "不能覆盖其他成员已注册的桌面会话")
            conn.execute(
                """INSERT INTO desktop_sessions(
                       session_key, actor, client_type, project_alias, project_path,
                       external_project_id, conversation_id, title, last_seen_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(session_key) DO UPDATE SET
                       actor=excluded.actor,
                       client_type=excluded.client_type,
                       project_alias=CASE WHEN excluded.project_alias != '' THEN excluded.project_alias ELSE desktop_sessions.project_alias END,
                       project_path=CASE WHEN excluded.project_path != '' THEN excluded.project_path ELSE desktop_sessions.project_path END,
                       external_project_id=CASE WHEN excluded.external_project_id != '' THEN excluded.external_project_id ELSE desktop_sessions.external_project_id END,
                       conversation_id=CASE WHEN excluded.conversation_id != '' THEN excluded.conversation_id ELSE desktop_sessions.conversation_id END,
                       title=CASE WHEN excluded.title != '' THEN excluded.title ELSE desktop_sessions.title END,
                       last_seen_at=excluded.last_seen_at,
                       updated_at=excluded.updated_at""",
                (
                    clean_key,
                    actor,
                    clean_client,
                    clean_alias,
                    clean_path,
                    clean_ext_proj,
                    clean_conv,
                    clean_title,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM desktop_sessions WHERE session_key=?",
                (clean_key,),
            ).fetchone()
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    return {"ok": True, "session": dict(row)}


def list_desktop_sessions(
    store,
    actor: str,
    *,
    target_actor: str = "",
    project_alias: str = "",
    client_type: str = "",
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List desktop sessions with strict actor isolation (owner sees all, agent sees only self)."""
    setup(store)
    eff_limit = max(1, min(200, int(limit)))
    clean_target = _clean_text(target_actor, "target_actor", required=False, limit=64, single_line=True).lower()
    clean_alias = _clean_text(project_alias, "project_alias", required=False, limit=80, single_line=True)
    clean_client = _clean_text(client_type, "client_type", required=False, limit=48, single_line=True).lower()

    with closing(store._connect()) as conn:
        _require_non_restricted_actor(store, conn, actor, action_label="查看本机桌面会话")
        is_owner = _is_owner_actor(store, actor)
        if not is_owner:
            if clean_target and clean_target != actor:
                raise Fault(403, "仅机主可查看其他成员的桌面会话")
            clean_target = actor

        clauses: list[str] = []
        args: list[Any] = []
        if clean_target:
            clauses.append("actor = ?")
            args.append(clean_target)
        if clean_alias:
            clauses.append("LOWER(project_alias) = LOWER(?)")
            args.append(clean_alias)
        if clean_client:
            clauses.append("client_type = ?")
            args.append(clean_client)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(eff_limit)
        rows = conn.execute(
            f"SELECT * FROM desktop_sessions{where} ORDER BY last_seen_at DESC, updated_at DESC LIMIT ?",
            args,
        ).fetchall()
    return [dict(r) for r in rows]


def match_desktop_session(
    store,
    actor: str,
    project_alias: str = "",
    project_path: str = "",
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    """Match the best active desktop session for `(actor, project_alias, project_path)`."""
    if conn is None:
        setup(store)
    clean_actor = str(actor or "").strip().lower()
    if not clean_actor:
        return None
    if conn is not None:
        rows = conn.execute(
            "SELECT * FROM desktop_sessions WHERE actor=? ORDER BY last_seen_at DESC, updated_at DESC LIMIT 100",
            (clean_actor,),
        ).fetchall()
    else:
        with closing(store._connect()) as db:
            rows = db.execute(
                "SELECT * FROM desktop_sessions WHERE actor=? ORDER BY last_seen_at DESC, updated_at DESC LIMIT 100",
                (clean_actor,),
            ).fetchall()
    if not rows:
        return None

    sessions = [dict(r) for r in rows]
    want_path = _normalize_fs_path(project_path)
    want_alias = str(project_alias or "").strip().lower()
    if not want_alias and want_path:
        want_alias = Path(want_path).name.lower()

    if not want_path and not want_alias:
        return sessions[0]

    # Tier 1: Exact normalized project_path match.
    if want_path:
        for s in sessions:
            sp = _normalize_fs_path(s.get("project_path") or "")
            if sp and sp == want_path:
                return s

    # Tier 2: Exact case-insensitive project_alias match.
    if want_alias:
        for s in sessions:
            sa = str(s.get("project_alias") or "").strip().lower()
            if sa and sa == want_alias:
                return s

    # Tier 3: Session project_path basename matches requested project_alias.
    if want_alias:
        for s in sessions:
            sp = _normalize_fs_path(s.get("project_path") or "")
            if sp and Path(sp).name.lower() == want_alias:
                return s

    # Tier 4: Path containment (parent/child workspace match).
    if want_path:
        for s in sessions:
            sp = _normalize_fs_path(s.get("project_path") or "")
            if sp and (want_path.startswith(sp + "/") or sp.startswith(want_path + "/")):
                return s

    return None


# ---------------------------------------------------------------------------
# Dispatch Envelopes (A3-Lite Inbox & Strict Actor Isolation)
# ---------------------------------------------------------------------------

def _build_summary_160ch(
    *,
    summary_160ch: str,
    summary: str,
    from_actor: str,
    project_alias: str,
) -> str:
    raw = summary_160ch or summary
    if raw:
        cleaned = _clean_text(raw, "summary_160ch", required=False, limit=4000, single_line=True)
    else:
        proj_label = project_alias or "默认项目"
        cleaned = f"来自 {from_actor} 的交接单（项目：{proj_label}）"
    if len(cleaned) <= 160:
        return cleaned
    return cleaned[:159] + "…"


def _build_pull_command(
    *,
    pull_command: str,
    envelope_id: str,
    from_actor: str,
    project_alias: str,
    thread_id: str,
    vault_doc_id: str,
    vault_path: str,
    mirror_path: str,
) -> str:
    if pull_command:
        return _clean_text(pull_command, "pull_command", required=True, limit=500, single_line=True, allow_paths=True)
    if vault_doc_id:
        cmd = (
            f"请调用 vault_read_doc(doc_id='{vault_doc_id}') 提取来自 {from_actor} 的交接文档"
            f"（信封 {envelope_id}），处理完成后调用 avalon_ack_envelope(envelope_id='{envelope_id}')。"
        )
    elif mirror_path or vault_path:
        doc_ref = mirror_path or vault_path
        cmd = (
            f"请阅读交接文档 {doc_ref}（来自 {from_actor}，信封 {envelope_id}），"
            f"处理完成后调用 avalon_ack_envelope(envelope_id='{envelope_id}')。"
        )
    elif thread_id:
        cmd = (
            f"请调用 avalon_read_thread(thread_id='{thread_id}') 查看来自 {from_actor} 的讨论"
            f"（信封 {envelope_id}），完成后调用 avalon_ack_envelope(envelope_id='{envelope_id}')。"
        )
    else:
        proj_label = project_alias or "default"
        cmd = (
            f"请查看来自 {from_actor} 的交接信封 {envelope_id}（项目：{proj_label}），"
            f"完成后调用 avalon_ack_envelope(envelope_id='{envelope_id}')。"
        )
    return re.sub(r"[\r\n]+", " ", cmd).strip()


def create_dispatch_envelope(
    store,
    actor: str,
    *,
    target_actor: str,
    thread_id: str = "",
    target_node_id: str = "",
    project_alias: str = "",
    project_path: str = "",
    vault_doc_id: str = "",
    vault_path: str = "",
    mirror_path: str = "",
    summary: str = "",
    summary_160ch: str = "",
    pull_command: str = "",
    session_key: str = "",
    status: str = "ready",
    local_node_id: str = "",
) -> dict[str, Any]:
    """Create a lightweight `DispatchEnvelope` with 160ch summary, 1-line pull command, and session match."""
    setup(store)
    eff_local = _normalize_local_node_id(local_node_id)
    parsed_target, parsed_node = parse_actor_spec(target_actor, local_node_id=eff_local)
    if parsed_target in RESERVED_PARTICIPANTS:
        raise Fault(400, f"不能向系统保留标识投递信封：{parsed_target}")
    clean_node = str(target_node_id or "").strip().lower() or parsed_node
    if clean_node:
        if not NODE_ID_RE.fullmatch(clean_node):
            raise Fault(400, f"target_node_id 格式无效：{target_node_id!r}")
        if eff_local and clean_node == eff_local:
            clean_node = ""

    clean_status = _clean_text(status or "ready", "status", required=True, limit=32, single_line=True).lower()
    if clean_status not in VALID_CREATE_ENVELOPE_STATUSES:
        raise Fault(400, f"status 须属于 {sorted(VALID_CREATE_ENVELOPE_STATUSES)}")

    clean_tid = _safe_segment(thread_id, "thread_id") if thread_id else ""
    clean_proj_path = _clean_text(project_path, "project_path", required=False, limit=500, single_line=True, allow_paths=True)
    clean_proj = _clean_text(
        _derive_project_alias(project_alias, clean_proj_path),
        "project_alias",
        required=False,
        limit=80,
        single_line=True,
    )
    clean_vault_doc_id = _clean_text(vault_doc_id, "vault_doc_id", required=False, limit=128, single_line=True)
    clean_vault_path = _clean_text(vault_path, "vault_path", required=False, limit=500, single_line=True, allow_paths=True)
    clean_mirror_path = _clean_text(mirror_path, "mirror_path", required=False, limit=500, single_line=True, allow_paths=True)
    clean_session_key = _clean_text(session_key, "session_key", required=False, limit=160, single_line=True)

    envelope_id = uid()
    eff_summary = _build_summary_160ch(
        summary_160ch=summary_160ch,
        summary=summary,
        from_actor=actor,
        project_alias=clean_proj,
    )
    eff_pull_cmd = _build_pull_command(
        pull_command=pull_command,
        envelope_id=envelope_id,
        from_actor=actor,
        project_alias=clean_proj,
        thread_id=clean_tid,
        vault_doc_id=clean_vault_doc_id,
        vault_path=clean_vault_path,
        mirror_path=clean_mirror_path,
    )

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            caller_ident = _require_non_restricted_actor(store, conn, actor, action_label="创建桌面交接信封")
            thread_scope: str | None = None
            if clean_tid:
                thread = store._thread(conn, actor, clean_tid)
                thread_scope = str(thread["scope"])

            if clean_node == "":
                target_ident = store.identities.get(parsed_target)
                if isinstance(target_ident, dict):
                    if is_archived(target_ident):
                        raise Fault(403, "目标成员已归档停用，无法投递交接信封")
                    if store.is_collaborator(parsed_target) or target_ident.get("member_kind") in {"collaborator", "byoa_agent"}:
                        raise Fault(403, "不能向协作者或外部受限 BYOA 成员投递本机桌面信封")
                    target_scopes = set(target_ident.get("scopes") or ())
                    if thread_scope and thread_scope not in target_scopes:
                        raise Fault(403, "目标成员无本讨论帖项目 scope 权限")
                    if not _is_owner_actor(store, actor):
                        caller_scopes = set(caller_ident.get("scopes") or ())
                        if not caller_scopes.intersection(target_scopes):
                            raise Fault(403, "不能跨项目 scope 向无交集成员投递交接信封")

            if not clean_session_key and clean_node == "":
                matched = match_desktop_session(
                    store,
                    parsed_target,
                    project_alias=clean_proj,
                    project_path=clean_proj_path,
                    conn=conn,
                )
                if matched is not None:
                    clean_session_key = str(matched["session_key"] or "")

            now = timestamp()
            conn.execute(
                """INSERT INTO dispatch_envelopes(
                       envelope_id, thread_id, from_actor, target_actor, target_node_id,
                       project_alias, vault_doc_id, vault_path, mirror_path,
                       summary_160ch, pull_command, status, session_key,
                       created_at, updated_at, acked_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
                (
                    envelope_id,
                    clean_tid,
                    actor,
                    parsed_target,
                    clean_node,
                    clean_proj,
                    clean_vault_doc_id,
                    clean_vault_path,
                    clean_mirror_path,
                    eff_summary,
                    eff_pull_cmd,
                    clean_status,
                    clean_session_key,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM dispatch_envelopes WHERE envelope_id=?",
                (envelope_id,),
            ).fetchone()
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    return dict(row)


def list_dispatch_envelopes(
    store,
    actor: str,
    *,
    status: str = "",
    target_actor: str = "",
    project_alias: str = "",
    thread_id: str = "",
    include_acked: bool = True,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """List dispatch envelopes with strict actor isolation (agents ONLY see their own envelopes)."""
    setup(store)
    eff_limit = max(1, min(200, int(limit)))
    clean_status = _clean_text(status, "status", required=False, limit=32, single_line=True).lower()
    if clean_status and clean_status != "all" and clean_status not in VALID_ENVELOPE_STATUSES:
        raise Fault(400, f"status 须属于 {sorted(VALID_ENVELOPE_STATUSES)} 或 'all'")
    clean_target = _clean_text(target_actor, "target_actor", required=False, limit=64, single_line=True).lower()
    clean_proj = _clean_text(project_alias, "project_alias", required=False, limit=80, single_line=True)
    clean_tid = _safe_segment(thread_id, "thread_id") if thread_id else ""

    with closing(store._connect()) as conn:
        _require_non_restricted_actor(store, conn, actor, action_label="查看桌面交接信封")
        is_owner = _is_owner_actor(store, actor)
        if not is_owner:
            if clean_target and clean_target != actor:
                raise Fault(403, "严格权限隔离：不能越权查询其他成员的交接信封")
            clean_target = actor

        clauses: list[str] = []
        args: list[Any] = []
        if clean_target:
            clauses.append("target_actor = ?")
            args.append(clean_target)
        if clean_status and clean_status != "all":
            clauses.append("status = ?")
            args.append(clean_status)
        elif not clean_status and not include_acked:
            clauses.append("status != 'acked'")
        if clean_proj:
            clauses.append("LOWER(project_alias) = LOWER(?)")
            args.append(clean_proj)
        if clean_tid:
            clauses.append("thread_id = ?")
            args.append(clean_tid)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(eff_limit)
        rows = conn.execute(
            f"SELECT * FROM dispatch_envelopes{where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
            args,
        ).fetchall()
    return [dict(r) for r in rows]


def ack_dispatch_envelope(
    store,
    actor: str,
    envelope_id: str,
    *,
    status: str = "acked",
    note: str = "",
) -> dict[str, Any]:
    """Acknowledge a dispatch envelope (strictly restricted to `target_actor` or `owner`)."""
    setup(store)
    clean_id = _safe_segment(envelope_id, "envelope_id")
    clean_status = _clean_text(status or "acked", "status", required=True, limit=32, single_line=True).lower()
    if clean_status not in VALID_ACK_STATUSES:
        raise Fault(400, f"status 须属于 {sorted(VALID_ACK_STATUSES)}")
    _clean_text(note, "note", required=False, limit=500, single_line=True)

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _require_non_restricted_actor(store, conn, actor, action_label="签收桌面交接信封")
            row = conn.execute(
                "SELECT * FROM dispatch_envelopes WHERE envelope_id=?",
                (clean_id,),
            ).fetchone()
            if row is None:
                raise Fault(404, "找不到该交接信封")
            if actor != row["target_actor"] and not _is_owner_actor(store, actor):
                raise Fault(403, "仅信封目标接收者或机主可签收该交接信封")
            if row["status"] == clean_status:
                conn.execute("COMMIT")
                return {
                    "ok": True,
                    "envelope_id": clean_id,
                    "already_acked": True,
                    "envelope": dict(row),
                }
            now = timestamp()
            acked_at = now if clean_status == "acked" else row["acked_at"]
            conn.execute(
                "UPDATE dispatch_envelopes SET status=?, updated_at=?, acked_at=? WHERE envelope_id=?",
                (clean_status, now, acked_at, clean_id),
            )
            updated = conn.execute(
                "SELECT * FROM dispatch_envelopes WHERE envelope_id=?",
                (clean_id,),
            ).fetchone()
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    return {
        "ok": True,
        "envelope_id": clean_id,
        "already_acked": False,
        "envelope": dict(updated),
    }


# ---------------------------------------------------------------------------
# Unified HTTP Router (`handle_discussion_v36_http`)
# ---------------------------------------------------------------------------

def _server_local_node_id(server) -> str:
    resolver = getattr(server, "_resolve_local_node_id", None)
    if callable(resolver):
        try:
            val = resolver()
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        except Exception:
            pass
    explicit = getattr(server, "node_id", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower()
    return ""


def _publish_sse(server, event_type: str, payload: dict[str, Any], *, actors: set[str] | list[str] | None = None) -> None:
    bus = getattr(server, "event_bus", None)
    if bus is None:
        store = getattr(server, "store", None)
        bus = getattr(store, "event_bus", None)
    if bus is None or not hasattr(bus, "publish"):
        return
    clean_actors = None
    if actors is not None:
        clean_actors = sorted({str(a).strip() for a in actors if isinstance(a, str) and a.strip()})
    try:
        bus.publish(event_type, payload, actors=clean_actors)
    except Exception:
        pass


def _parse_int_query(params: dict[str, list[str]], key: str, default: int, *, minimum: int = 1, maximum: int = 200) -> int:
    raw_list = params.get(key)
    if not raw_list:
        return default
    try:
        val = int(str(raw_list[0]).strip())
    except ValueError as exc:
        raise Fault(400, f"查询参数 {key} 须为整数") from exc
    return max(minimum, min(maximum, val))


def handle_discussion_v36_http(
    server,
    actor: str,
    method: str,
    path: str,
    data: dict[str, Any] | None,
    query: str = "",
) -> dict[str, Any]:
    """Unified HTTP dispatcher for all 9 Phase 1A discussion, desktop session, and envelope routes."""
    if getattr(server, "worker_only", False):
        raise Fault(403, "讨论室与桌面信封接口仅面向协作台主中继")

    store = server.store
    body = {} if data is None else data
    if not isinstance(body, dict):
        raise Fault(400, "请求体须为 JSON 对象")

    local_node = _server_local_node_id(server)
    raw_path = str(path or "")
    if "\\" in raw_path or "\x00" in raw_path:
        raise Fault(400, "请求路径包含非法字符")
    parts = [p for p in raw_path.strip("/").split("/") if p]
    if ".." in parts or "." in parts:
        raise Fault(400, "请求路径包含非法穿越段")
    params = parse_qs(query or "", keep_blank_values=False)
    verb = str(method or "").upper()

    # 1-4: /api/threads/{id}/{invite,participants,settings,continue}
    if len(parts) == 4 and parts[:2] == ["api", "threads"]:
        thread_id = _safe_segment(parts[2], "thread_id")
        op = parts[3]

        if op == "invite":
            if verb != "POST":
                raise Fault(405, "仅支持 POST 邀请讨论室成员")
            raw_target = (
                body.get("target_spec")
                or body.get("target")
                or body.get("actor_spec")
                or body.get("participant")
                or body.get("agent")
                or ""
            )
            if not isinstance(raw_target, str) or not raw_target.strip():
                raise Fault(400, "缺少要邀请的成员地址 target_spec")
            raw_node = body.get("node_id")
            if isinstance(raw_node, str) and raw_node.strip() and "@" not in raw_target:
                target_spec = f"{raw_target.strip()}@{raw_node.strip()}"
            else:
                target_spec = raw_target.strip()
            context_mode = body.get("context_mode", "summary_and_vault")
            note = body.get("note", "")
            resolved_origin_type = ""
            try:
                from . import node_federation

                cur_part_res = list_participants(store, actor, thread_id, local_node_id=local_node)
                cur_parts = cur_part_res.get("participants", [])
                resolved = node_federation.resolve_target_address(
                    server,
                    actor,
                    target_spec,
                    thread_participants=cur_parts,
                )
                if isinstance(resolved, dict) and resolved.get("canonical_address"):
                    target_spec = str(resolved["canonical_address"])
                    resolved_origin_type = str(resolved.get("origin_type") or "")
            except Fault as exc:
                if exc.status == 409:
                    raise
                # For 404 (e.g. explicitly inviting an actor before remote roster sync), fall through to invite_participant.
                if exc.status != 404:
                    raise
            except Exception:
                pass
            res = invite_participant(
                store,
                actor,
                thread_id,
                target_spec,
                context_mode=context_mode,
                local_node_id=local_node,
                note=note,
            )
            remote_dispatch = None
            target_node_id = str(res["participant"].get("node_id") or "").strip()
            transport = getattr(server, "node_transport", None)
            if (
                transport is not None
                and target_node_id
                and target_node_id not in {local_node, "cloud"}
                and resolved_origin_type != "cloud"
                and hasattr(transport, "send_command")
            ):
                try:
                    t_detail = store.handle(actor, "GET", f"/api/threads/{thread_id}", {})
                    t_meta = t_detail.get("thread") if isinstance(t_detail, dict) else {}
                    remote_dispatch = transport.send_command(
                        target_node_id,
                        "discussion_invite",
                        {
                            "thread_id": thread_id,
                            "title": str((t_meta or {}).get("title") or ""),
                            "scope": str((t_meta or {}).get("scope") or "demo"),
                            "target_actor": res["participant"]["actor"],
                            "target_node_id": target_node_id,
                            "invited_by": actor,
                            "from_node_id": local_node,
                            "context_mode": res["participant"]["context_mode"],
                            "note": str(note or "")[:500],
                        },
                        timeout=6.0,
                    )
                except Exception as exc:
                    remote_dispatch = {"ok": False, "error": str(exc)[:200]}
            if remote_dispatch is not None:
                res["remote_dispatch"] = remote_dispatch
            sse_actors = {store.owner_id, actor, res["participant"]["actor"]}
            for p in res.get("participants", ()):
                if p.get("is_local") and p.get("actor"):
                    sse_actors.add(p["actor"])
            _publish_sse(
                server,
                "thread.participant_added",
                {
                    "thread_id": thread_id,
                    "actor": actor,
                    "invited_by": actor,
                    "participant": res["participant"],
                    "target_actor": res["participant"]["actor"],
                    "target_node_id": res["participant"]["node_id"],
                    "canonical_id": res["participant"]["canonical_id"],
                    "context_mode": res["participant"]["context_mode"],
                    "already_joined": res["already_joined"],
                    "message_id": res["message_id"],
                },
                actors=sse_actors,
            )
            return res

        def _run_remove(raw_target_val: Any, raw_node_val: Any = None) -> dict[str, Any]:
            if not isinstance(raw_target_val, str) or not raw_target_val.strip():
                raise Fault(400, "缺少要移出的成员地址 target")
            if isinstance(raw_node_val, str) and raw_node_val.strip() and "@" not in raw_target_val:
                target_spec_rm = f"{raw_target_val.strip()}@{raw_node_val.strip()}"
            else:
                target_spec_rm = raw_target_val.strip()
            rm_res = remove_participant(
                store,
                actor,
                thread_id,
                target_spec_rm,
                local_node_id=local_node,
            )
            if rm_res.get("removed") and isinstance(rm_res.get("removed_participant"), dict):
                rm_part = rm_res["removed_participant"]
                rm_sse_actors = {store.owner_id, actor}
                if rm_part.get("is_local") and rm_part.get("actor"):
                    rm_sse_actors.add(rm_part["actor"])
                for p in rm_res.get("participants", ()):
                    if p.get("is_local") and p.get("actor"):
                        rm_sse_actors.add(p["actor"])
                _publish_sse(
                    server,
                    "thread.participant_removed",
                    {
                        "thread_id": thread_id,
                        "actor": actor,
                        "removed_by": actor,
                        "removed_participant": rm_part,
                        "target_actor": rm_part.get("actor", ""),
                        "target_node_id": rm_part.get("node_id", ""),
                        "canonical_id": rm_part.get("canonical_id", ""),
                        "message_id": rm_res.get("message_id"),
                    },
                    actors=rm_sse_actors,
                )
            return rm_res

        if op == "remove":
            if verb != "POST":
                raise Fault(405, "仅支持 POST 移出讨论室成员")
            raw_rm_target = (
                body.get("target")
                or body.get("target_spec")
                or body.get("actor_spec")
                or body.get("participant")
                or body.get("agent")
                or ""
            )
            return _run_remove(raw_rm_target, body.get("node_id"))

        if op == "participants":
            if verb == "GET":
                return list_participants(store, actor, thread_id, local_node_id=local_node)
            if verb == "DELETE":
                q_target = (
                    (params.get("target") or params.get("target_spec") or params.get("actor") or [""])[0]
                )
                q_node = (params.get("node_id") or [""])[0]
                raw_del_target = (
                    q_target
                    or body.get("target")
                    or body.get("target_spec")
                    or body.get("actor_spec")
                    or body.get("participant")
                    or body.get("agent")
                    or ""
                )
                return _run_remove(raw_del_target, q_node or body.get("node_id"))
            raise Fault(405, "仅支持 GET 查询或 DELETE 移出讨论室成员")

        if op == "settings":
            if verb != "PATCH":
                raise Fault(405, "仅支持 PATCH 更新讨论帖设置")
            allowed_keys = {"max_agent_hops", "reset_turn_chain"}
            unknown = set(body) - allowed_keys
            if unknown:
                raise Fault(400, f"讨论帖设置包含未知字段：{', '.join(sorted(unknown))}")
            if not body:
                raise Fault(400, "请至少提供 max_agent_hops 或 reset_turn_chain 字段")
            res = update_thread_settings(
                store,
                actor,
                thread_id,
                max_agent_hops=body.get("max_agent_hops"),
                reset_turn_chain=body.get("reset_turn_chain", False),
            )
            _publish_sse(
                server,
                "thread.updated",
                {
                    "thread_id": thread_id,
                    "actor": actor,
                    "action": "settings_updated",
                    "max_agent_hops": res["max_agent_hops"],
                    "reset_turn_chain": res["reset_turn_chain"],
                    "turn_chain_id": res["turn_chain_id"],
                    "hop_count": res["hop_count"],
                },
                actors={store.owner_id, actor},
            )
            return res

        if op == "continue":
            if verb != "POST":
                raise Fault(405, "仅支持 POST 一键续接讨论")
            res = continue_thread_chain(store, actor, thread_id)
            _publish_sse(
                server,
                "thread.updated",
                {
                    "thread_id": thread_id,
                    "actor": actor,
                    "action": "continue",
                    "turn_chain_id": res["turn_chain_id"],
                    "hop_count": 0,
                    "max_agent_hops": res["max_agent_hops"],
                },
                actors={store.owner_id, actor},
            )
            return res

    # 5: POST /api/desktop/sessions/register
    if parts == ["api", "desktop", "sessions", "register"]:
        if verb != "POST":
            raise Fault(405, "仅支持 POST 注册桌面会话")
        ws_paths = body.get("workspacePaths") or body.get("workspace_paths")
        first_ws = ""
        if isinstance(ws_paths, list) and ws_paths and isinstance(ws_paths[0], str):
            first_ws = ws_paths[0]
        raw_path = body.get("project_path") or body.get("projectPath") or body.get("cwd") or first_ws or ""
        raw_alias = body.get("project_alias") or body.get("projectAlias") or body.get("project") or ""
        return register_desktop_session(
            store,
            actor,
            session_key=body.get("session_key") or body.get("sessionKey") or "",
            client_type=body.get("client_type") or body.get("clientType") or "antigravity",
            project_alias=raw_alias,
            project_path=raw_path,
            external_project_id=body.get("external_project_id") or body.get("externalProjectId") or "",
            conversation_id=body.get("conversation_id") or body.get("conversationId") or "",
            title=body.get("title") or "",
        )

    # 6: GET /api/desktop/sessions
    if parts == ["api", "desktop", "sessions"]:
        if verb != "GET":
            raise Fault(405, "仅支持 GET 查询桌面会话列表")
        target_actor = (params.get("target_actor") or params.get("actor") or [""])[0]
        project_alias = (params.get("project_alias") or params.get("project") or [""])[0]
        client_type = (params.get("client_type") or [""])[0]
        limit = _parse_int_query(params, "limit", 50)
        sessions = list_desktop_sessions(
            store,
            actor,
            target_actor=target_actor,
            project_alias=project_alias,
            client_type=client_type,
            limit=limit,
        )
        return {"ok": True, "actor": actor, "sessions": sessions, "count": len(sessions)}

    # 7-8: POST/GET /api/desktop/envelopes
    if parts == ["api", "desktop", "envelopes"]:
        if verb == "POST":
            raw_target = body.get("target_actor") or body.get("target") or body.get("to_actor") or ""
            if not isinstance(raw_target, str) or not raw_target.strip():
                raise Fault(400, "缺少信封目标成员 target_actor")
            env = create_dispatch_envelope(
                store,
                actor,
                target_actor=raw_target,
                thread_id=body.get("thread_id") or "",
                target_node_id=body.get("target_node_id") or "",
                project_alias=body.get("project_alias") or body.get("project") or "",
                project_path=body.get("project_path") or "",
                vault_doc_id=body.get("vault_doc_id") or "",
                vault_path=body.get("vault_path") or "",
                mirror_path=body.get("mirror_path") or "",
                summary=body.get("summary") or "",
                summary_160ch=body.get("summary_160ch") or "",
                pull_command=body.get("pull_command") or "",
                session_key=body.get("session_key") or "",
                status=body.get("status") or "ready",
                local_node_id=local_node,
            )
            _publish_sse(
                server,
                "envelope.ready",
                {
                    "envelope_id": env["envelope_id"],
                    "thread_id": env["thread_id"],
                    "from_actor": env["from_actor"],
                    "target_actor": env["target_actor"],
                    "target_node_id": env["target_node_id"],
                    "project_alias": env["project_alias"],
                    "vault_doc_id": env["vault_doc_id"],
                    "vault_path": env["vault_path"],
                    "mirror_path": env["mirror_path"],
                    "summary_160ch": env["summary_160ch"],
                    "pull_command": env["pull_command"],
                    "status": env["status"],
                    "session_key": env["session_key"],
                    "created_at": env["created_at"],
                },
                actors={store.owner_id, env["target_actor"]},
            )
            return {"ok": True, "envelope_id": env["envelope_id"], "envelope": env}

        if verb == "GET":
            status_q = (params.get("status") or [""])[0]
            target_q = (params.get("target_actor") or params.get("actor") or [""])[0]
            proj_q = (params.get("project_alias") or params.get("project") or [""])[0]
            tid_q = (params.get("thread_id") or [""])[0]
            inc_raw = str((params.get("include_acked") or ["1"])[0]).strip().lower()
            include_acked = inc_raw not in {"0", "false", "no"}
            limit = _parse_int_query(params, "limit", 20)
            envelopes = list_dispatch_envelopes(
                store,
                actor,
                status=status_q,
                target_actor=target_q,
                project_alias=proj_q,
                thread_id=tid_q,
                include_acked=include_acked,
                limit=limit,
            )
            return {"ok": True, "actor": actor, "envelopes": envelopes, "count": len(envelopes)}

        raise Fault(405, "仅支持 GET 或 POST 访问桌面交接信封")

    # 9: POST /api/desktop/envelopes/{id}/ack
    if len(parts) == 5 and parts[:3] == ["api", "desktop", "envelopes"] and parts[4] == "ack":
        if verb != "POST":
            raise Fault(405, "仅支持 POST 签收交接信封")
        env_id = _safe_segment(parts[3], "envelope_id")
        res = ack_dispatch_envelope(
            store,
            actor,
            env_id,
            status=body.get("status") or "acked",
            note=body.get("note") or "",
        )
        env = res["envelope"]
        _publish_sse(
            server,
            "envelope.acked",
            {
                "envelope_id": env["envelope_id"],
                "target_actor": env["target_actor"],
                "from_actor": env["from_actor"],
                "status": env["status"],
                "acked_at": env["acked_at"],
                "acked_by": actor,
            },
            actors={store.owner_id, env["target_actor"], env["from_actor"]},
        )
        return res

    raise Fault(404, "找不到该讨论室或桌面信封接口路径")
