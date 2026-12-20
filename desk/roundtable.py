"""Avalon N-Party Multi-Human + Multi-Agent Round Table core engine.

Design decisions enforced in code and schema:
- Separate tables from `threads`/`tasks`/`messages` (decision 4A); cross-referenced via `roundtable_links`.
- Upgraded M-human + N-agent scope: room-scoped zero-trust (`scopes: []` collaborators & BYOA MCP agents
  access ONLY roundtables where they hold an active seat in `roundtable_participants`).
- Strict backward compatibility for legacy `owner_only` single-human roundtables:
  * inline `materials` keeps the 16 KiB safety cap,
  * `participants: []` remains rejected unless `visibility == 'multi_human'` with `humans`,
  * `owner_only` auto-pulls `project_memory` with an independent budget,
  * single active human `conclude_roundtable` uses the V1 fast-path into `converged`/`closed`.
- Multi-human roundtables (`visibility == 'multi_human'`) default to `share_project_memory=0`,
  `share_host_git=0`, free human turns (even while AI is paused, without advancing `max_rounds`),
  uncapped multi-source `roundtable_context_cards` (up to 2 MiB with transparent zlib storage and
  `PRIVATE_MATERIAL` scanning), rolling structured `roundtable_compactions`, BYOA `principal_actor`
  ownership with optional per-seat `human_gated` approval, atomic cascading revocation, and three-state
  versioned multi-human sign-off (`signed` / `reserved` / `objected` + automatic `stale` dismissal).
"""
from contextlib import closing
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from urllib.parse import parse_qs

from . import handoff_ledger
from .admin import create_once
from .cloud_actor import canonical_id
from .fs_compat import ensure_private_dir
from .pair_registry import CODE_ALPHABET
from .public_text import PRIVATE_MATERIAL
from .roundtable_compaction import (
    INLINE_COMPRESS_THRESHOLD,
    MAX_UNCOMPRESSED_TEXT_BYTES,
    assemble_layered_prompt_context,
    decode_large_text,
    encode_large_text,
    extract_card_summary,
    maybe_compact_turns,
)
from .store import Fault, as_json, is_archived, string, timestamp, uid


MAX_AI_PARTICIPANTS = 32
MAX_HUMANS = 32
MAX_PROJECT_BINDINGS = 4
MAX_MATERIALS = 32
MAX_MATERIAL_BYTES = 16 * 1024  # Intentionally matches discussion.py 16 KiB safety cap for legacy inline materials.
MAX_PROJECT_CONTEXT_BYTES = 16 * 1024  # Independent budget so materials never starve project_memory.
MAX_VERIFICATION_STDOUT_BYTES = 8 * 1024
MAX_TURN_CHARS = 4000  # Retained constant for backward compatibility; multi-human turns support up to 2 MiB.
MAX_KEY_LEN = 160
DEFAULT_MAX_ROUNDS = 4
MIN_MAX_ROUNDS = 1
MAX_MAX_ROUNDS = 24
MAX_BATCH_ITEMS = 32
MAX_CONTEXT_CARDS = 256
MAX_MENTIONS_PER_TURN = 16
DEFAULT_INVITE_TTL_SECONDS = 24 * 3600
MAX_INVITE_TTL_SECONDS = 30 * 86400

SEAT_ROLES = frozenset({"architect", "engineer", "reviewer", "security", "researcher", "domain", "participant"})
MODES = frozenset({"manual", "autonomous"})
STANCES = frozenset({"analysis", "agree", "disagree", "proposal", "question", "moderation", "verification", "arbitration"})
STATUSES = frozenset({"open", "paused", "converged", "closed"})
VISIBILITIES = frozenset({"owner_only", "multi_human"})
DISCUSSION_STYLES = frozenset({"roundtable", "hybrid"})
MENTION_TRIGGER_POLICIES = frozenset({"moderator_only", "allowlisted_humans", "manual_confirm"})
SIGNOFF_POLICIES = frozenset({"all_active_humans", "moderator_final"})
SIGNOFF_DECISIONS = frozenset({"pending", "signed", "reserved", "objected", "stale"})
SUBMITTABLE_SIGNOFF_DECISIONS = frozenset({"signed", "reserved", "objected"})
AGENT_MODES = frozenset({"host_local", "byoa_mcp"})
SPEAK_POLICIES = frozenset({"direct", "human_gated"})
ACTOR_KINDS = frozenset({"human", "agent"})
PARTICIPANT_STATUSES = frozenset({"active", "removed"})
APPROVAL_STATES = frozenset({"published", "pending_principal"})
INVITE_TARGET_ROLES = frozenset({"human", "participant"})

PROJECT_ALIAS_RE = re.compile(r"^[a-zA-Z0-9\u4e00-\u9fff][a-zA-Z0-9\u4e00-\u9fff._:/ -]{0,79}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")
COMMIT_HEAD_RE = re.compile(r"^[A-Za-z0-9._/-]{1,80}$")
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_-])@([a-zA-Z][a-zA-Z0-9._-]{0,47})")

_MIGRATION_LOCK = threading.Lock()

_REQUIRED_TABLES = frozenset({
    "roundtables",
    "roundtable_participants",
    "roundtable_turns",
    "roundtable_links",
    "roundtable_verifications",
    "roundtable_batches",
    "roundtable_invites",
    "roundtable_context_cards",
    "roundtable_compactions",
    "roundtable_signoffs",
})

_ROUNDTABLES_V3_COLUMNS = (
    ("project_bindings_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("project_context_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("mode", "TEXT NOT NULL DEFAULT 'manual'"),
    ("max_rounds", "INTEGER NOT NULL DEFAULT 4"),
    ("visibility", "TEXT NOT NULL DEFAULT 'owner_only'"),
    ("discussion_style", "TEXT NOT NULL DEFAULT 'roundtable'"),
    ("share_project_memory", "INTEGER NOT NULL DEFAULT 1"),
    ("share_host_git", "INTEGER NOT NULL DEFAULT 1"),
    ("mention_trigger_policy", "TEXT NOT NULL DEFAULT 'moderator_only'"),
    ("mention_budget_per_human", "INTEGER NOT NULL DEFAULT 6"),
    ("signoff_policy", "TEXT NOT NULL DEFAULT 'all_active_humans'"),
    ("conclusion_revision", "INTEGER NOT NULL DEFAULT 0"),
    ("draft_conclusion_json", "TEXT"),
)

_PARTICIPANTS_REQUIRED_TOKENS = (
    "'human'",
    "seat_role",
    "actor_kind",
    "status",
    "principal_actor",
    "agent_mode",
    "speak_policy",
    "can_command_ai",
    "invited_by",
    "revoked_at",
    "revoked_by",
)

_TURNS_REQUIRED_TOKENS = (
    "'human'",
    "on_behalf_of",
    "mentions_json",
    "target_actors_json",
    "approval_state",
    "approved_by",
    "approved_at",
    "redacted",
    "excluded_from_context",
    "text_gzip",
    "byte_size",
)

_CREATE_ROUNDTABLES_SQL = """
CREATE TABLE IF NOT EXISTS roundtables (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    topic TEXT NOT NULL,
    moderator TEXT NOT NULL,
    materials_json TEXT NOT NULL,
    project_bindings_json TEXT NOT NULL DEFAULT '[]',
    project_context_json TEXT NOT NULL DEFAULT '[]',
    mode TEXT NOT NULL DEFAULT 'manual' CHECK (mode IN ('manual', 'autonomous')),
    max_rounds INTEGER NOT NULL DEFAULT 4,
    status TEXT NOT NULL CHECK (status IN ('open', 'paused', 'converged', 'closed')),
    next_speaker TEXT,
    round_number INTEGER NOT NULL DEFAULT 1,
    conclusion_json TEXT,
    visibility TEXT NOT NULL DEFAULT 'owner_only',
    discussion_style TEXT NOT NULL DEFAULT 'roundtable',
    share_project_memory INTEGER NOT NULL DEFAULT 1,
    share_host_git INTEGER NOT NULL DEFAULT 1,
    mention_trigger_policy TEXT NOT NULL DEFAULT 'moderator_only',
    mention_budget_per_human INTEGER NOT NULL DEFAULT 6,
    signoff_policy TEXT NOT NULL DEFAULT 'all_active_humans',
    conclusion_revision INTEGER NOT NULL DEFAULT 0,
    draft_conclusion_json TEXT,
    request_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    concluded_at TEXT,
    UNIQUE(moderator, request_key)
)
"""

_PARTICIPANTS_TABLE_BODY = """(
    roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
    actor TEXT NOT NULL,
    seat INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('moderator', 'human', 'participant')),
    seat_role TEXT NOT NULL DEFAULT 'participant',
    actor_kind TEXT NOT NULL DEFAULT 'agent' CHECK (actor_kind IN ('human', 'agent')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'removed')),
    principal_actor TEXT,
    agent_mode TEXT NOT NULL DEFAULT 'host_local' CHECK (agent_mode IN ('host_local', 'byoa_mcp')),
    speak_policy TEXT NOT NULL DEFAULT 'direct' CHECK (speak_policy IN ('direct', 'human_gated')),
    can_command_ai INTEGER NOT NULL DEFAULT 0,
    invited_by TEXT,
    revoked_at TEXT,
    revoked_by TEXT,
    added_at TEXT NOT NULL,
    PRIMARY KEY(roundtable_id, actor)
)"""

_TURNS_TABLE_BODY = """(
    id TEXT PRIMARY KEY,
    roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
    seq INTEGER NOT NULL,
    round_number INTEGER NOT NULL,
    actor TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('moderator', 'human', 'participant')),
    stance TEXT NOT NULL,
    text TEXT NOT NULL,
    reply_to TEXT REFERENCES roundtable_turns(id),
    on_behalf_of TEXT,
    mentions_json TEXT NOT NULL DEFAULT '[]',
    target_actors_json TEXT NOT NULL DEFAULT '[]',
    approval_state TEXT NOT NULL DEFAULT 'published' CHECK (approval_state IN ('published', 'pending_principal')),
    approved_by TEXT,
    approved_at TEXT,
    redacted INTEGER NOT NULL DEFAULT 0,
    excluded_from_context INTEGER NOT NULL DEFAULT 0,
    text_gzip BLOB,
    byte_size INTEGER NOT NULL DEFAULT 0,
    request_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(roundtable_id, actor, request_key)
)"""

_AUX_TABLE_DDLS = (
    """CREATE TABLE IF NOT EXISTS roundtable_links (
        id TEXT PRIMARY KEY,
        roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
        link_kind TEXT NOT NULL CHECK (link_kind IN ('dispatch_task', 'handoff')),
        target_thread_id TEXT NOT NULL REFERENCES threads(id),
        target_task_id TEXT REFERENCES tasks(id),
        target_handoff_id TEXT,
        note TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS roundtable_verifications (
        id TEXT PRIMARY KEY,
        roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
        project TEXT NOT NULL,
        command TEXT NOT NULL,
        exit_code INTEGER NOT NULL,
        summary TEXT NOT NULL,
        stdout_excerpt TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS roundtable_batches (
        roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
        actor TEXT NOT NULL,
        request_key TEXT NOT NULL,
        result_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY(roundtable_id, actor, request_key)
    )""",
    """CREATE TABLE IF NOT EXISTS roundtable_invites (
        id TEXT PRIMARY KEY,
        roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
        code_hash TEXT NOT NULL UNIQUE,
        target_role TEXT NOT NULL CHECK (target_role IN ('human', 'participant')),
        principal_actor TEXT,
        agent_mode TEXT NOT NULL DEFAULT 'byoa_mcp',
        speak_policy TEXT NOT NULL DEFAULT 'direct',
        seat_role TEXT NOT NULL DEFAULT 'participant',
        created_by TEXT NOT NULL,
        max_uses INTEGER NOT NULL DEFAULT 1,
        used_count INTEGER NOT NULL DEFAULT 0,
        expires_at TEXT NOT NULL,
        revoked_at TEXT,
        request_key TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(roundtable_id, created_by, request_key)
    )""",
    """CREATE TABLE IF NOT EXISTS roundtable_context_cards (
        id TEXT PRIMARY KEY,
        roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
        owner_actor TEXT NOT NULL,
        source_node TEXT NOT NULL DEFAULT '',
        project_alias TEXT NOT NULL DEFAULT '',
        branch_ref TEXT NOT NULL DEFAULT '',
        commit_head TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        content_text TEXT NOT NULL DEFAULT '',
        content_gzip BLOB,
        byte_size INTEGER NOT NULL DEFAULT 0,
        pinned INTEGER NOT NULL DEFAULT 0,
        withdrawn_at TEXT,
        withdrawn_by TEXT,
        request_key TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(roundtable_id, owner_actor, request_key)
    )""",
    """CREATE TABLE IF NOT EXISTS roundtable_compactions (
        id TEXT PRIMARY KEY,
        roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
        seq_from INTEGER NOT NULL,
        seq_to INTEGER NOT NULL,
        summary_json TEXT NOT NULL,
        source_bytes INTEGER NOT NULL DEFAULT 0,
        compacted_bytes INTEGER NOT NULL DEFAULT 0,
        strategy TEXT NOT NULL DEFAULT 'extractive_structured',
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS roundtable_signoffs (
        roundtable_id TEXT NOT NULL REFERENCES roundtables(id),
        conclusion_revision INTEGER NOT NULL,
        actor TEXT NOT NULL,
        decision TEXT NOT NULL CHECK (decision IN ('pending', 'signed', 'reserved', 'objected', 'stale')),
        dissent_text TEXT NOT NULL DEFAULT '',
        reserved_points_json TEXT NOT NULL DEFAULT '[]',
        signature TEXT,
        signed_at TEXT,
        PRIMARY KEY (roundtable_id, conclusion_revision, actor)
    )""",
)

_INDEX_DDLS = (
    "CREATE INDEX IF NOT EXISTS rt_status_idx ON roundtables(status, updated_at)",
    "CREATE INDEX IF NOT EXISTS rt_parts_actor_idx ON roundtable_participants(actor, status)",
    "CREATE INDEX IF NOT EXISTS rt_turns_seq_idx ON roundtable_turns(roundtable_id, seq)",
    "CREATE INDEX IF NOT EXISTS rt_links_idx ON roundtable_links(roundtable_id)",
    "CREATE INDEX IF NOT EXISTS rt_verifications_idx ON roundtable_verifications(roundtable_id, created_at)",
    "CREATE INDEX IF NOT EXISTS rt_invites_rt_idx ON roundtable_invites(roundtable_id, created_at)",
    "CREATE INDEX IF NOT EXISTS rt_cards_rt_idx ON roundtable_context_cards(roundtable_id, created_at)",
    "CREATE INDEX IF NOT EXISTS rt_compact_rt_idx ON roundtable_compactions(roundtable_id, seq_to)",
    "CREATE INDEX IF NOT EXISTS rt_signoffs_rev_idx ON roundtable_signoffs(roundtable_id, conclusion_revision)",
)

SCHEMA = (
    ";\n".join([
        _CREATE_ROUNDTABLES_SQL,
        f"CREATE TABLE IF NOT EXISTS roundtable_participants {_PARTICIPANTS_TABLE_BODY}",
        f"CREATE TABLE IF NOT EXISTS roundtable_turns {_TURNS_TABLE_BODY}",
        *_AUX_TABLE_DDLS,
        *_INDEX_DDLS,
    ])
    + ";\n"
)


def _ensure_column(conn, table, column, ddl):
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _schema_is_current(conn):
    """Fast read-only probe checking V3 tables, CHECK constraints, and columns (zero write locks)."""
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name LIKE 'roundtable%'"
    ).fetchall()
    ddl_map = {r["name"]: (r["sql"] or "") for r in rows}
    if not _REQUIRED_TABLES.issubset(ddl_map.keys()):
        return False
    part_ddl = ddl_map["roundtable_participants"]
    if not all(tok in part_ddl for tok in _PARTICIPANTS_REQUIRED_TOKENS):
        return False
    turn_ddl = ddl_map["roundtable_turns"]
    if not all(tok in turn_ddl for tok in _TURNS_REQUIRED_TOKENS):
        return False
    rt_cols = {r["name"] for r in conn.execute("PRAGMA table_info(roundtables)").fetchall()}
    required_rt_cols = {col for col, _ in _ROUNDTABLES_V3_COLUMNS}
    if not required_rt_cols.issubset(rt_cols):
        return False
    return True


def _rebuild_participants_table(conn):
    existing_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='roundtable_participants'"
    ).fetchone()
    if existing_sql_row is None:
        conn.execute(f"CREATE TABLE roundtable_participants {_PARTICIPANTS_TABLE_BODY}")
        return
    sql_text = existing_sql_row["sql"] or ""
    if all(tok in sql_text for tok in _PARTICIPANTS_REQUIRED_TOKENS):
        return
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(roundtable_participants)").fetchall()}
    conn.execute("DROP TABLE IF EXISTS roundtable_participants_v3_new")
    conn.execute(f"CREATE TABLE roundtable_participants_v3_new {_PARTICIPANTS_TABLE_BODY}")
    seat_role_expr = (
        "COALESCE(seat_role, CASE WHEN role='moderator' THEN 'moderator' ELSE 'participant' END)"
        if "seat_role" in cols
        else "CASE WHEN role='moderator' THEN 'moderator' ELSE 'participant' END"
    )
    actor_kind_expr = (
        "COALESCE(actor_kind, CASE WHEN role IN ('moderator','human') THEN 'human' ELSE 'agent' END)"
        if "actor_kind" in cols
        else "CASE WHEN role IN ('moderator','human') THEN 'human' ELSE 'agent' END"
    )
    status_expr = "COALESCE(status, 'active')" if "status" in cols else "'active'"
    principal_expr = "principal_actor" if "principal_actor" in cols else "NULL"
    agent_mode_expr = "COALESCE(agent_mode, 'host_local')" if "agent_mode" in cols else "'host_local'"
    speak_policy_expr = "COALESCE(speak_policy, 'direct')" if "speak_policy" in cols else "'direct'"
    can_cmd_expr = (
        "COALESCE(can_command_ai, CASE WHEN role='moderator' THEN 1 ELSE 0 END)"
        if "can_command_ai" in cols
        else "CASE WHEN role='moderator' THEN 1 ELSE 0 END"
    )
    invited_by_expr = "invited_by" if "invited_by" in cols else "NULL"
    revoked_at_expr = "revoked_at" if "revoked_at" in cols else "NULL"
    revoked_by_expr = "revoked_by" if "revoked_by" in cols else "NULL"
    conn.execute(
        f"""INSERT INTO roundtable_participants_v3_new(
                roundtable_id, actor, seat, role, seat_role, actor_kind, status,
                principal_actor, agent_mode, speak_policy, can_command_ai,
                invited_by, revoked_at, revoked_by, added_at
            )
            SELECT
                roundtable_id, actor, seat, role,
                {seat_role_expr},
                {actor_kind_expr},
                {status_expr},
                {principal_expr},
                {agent_mode_expr},
                {speak_policy_expr},
                {can_cmd_expr},
                {invited_by_expr},
                {revoked_at_expr},
                {revoked_by_expr},
                added_at
            FROM roundtable_participants"""
    )
    conn.execute("DROP TABLE roundtable_participants")
    conn.execute("ALTER TABLE roundtable_participants_v3_new RENAME TO roundtable_participants")


def _rebuild_turns_table(conn):
    existing_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='roundtable_turns'"
    ).fetchone()
    if existing_sql_row is None:
        conn.execute(f"CREATE TABLE roundtable_turns {_TURNS_TABLE_BODY}")
        return
    sql_text = existing_sql_row["sql"] or ""
    if all(tok in sql_text for tok in _TURNS_REQUIRED_TOKENS):
        return
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(roundtable_turns)").fetchall()}
    conn.execute("DROP TABLE IF EXISTS roundtable_turns_v3_new")
    conn.execute(f"CREATE TABLE roundtable_turns_v3_new {_TURNS_TABLE_BODY}")
    on_behalf_expr = "on_behalf_of" if "on_behalf_of" in cols else "NULL"
    mentions_expr = "COALESCE(mentions_json, '[]')" if "mentions_json" in cols else "'[]'"
    targets_expr = "COALESCE(target_actors_json, '[]')" if "target_actors_json" in cols else "'[]'"
    approval_expr = "COALESCE(approval_state, 'published')" if "approval_state" in cols else "'published'"
    approved_by_expr = "approved_by" if "approved_by" in cols else "NULL"
    approved_at_expr = "approved_at" if "approved_at" in cols else "NULL"
    redacted_expr = "COALESCE(redacted, 0)" if "redacted" in cols else "0"
    excluded_expr = "COALESCE(excluded_from_context, 0)" if "excluded_from_context" in cols else "0"
    gzip_expr = "text_gzip" if "text_gzip" in cols else "NULL"
    byte_size_expr = (
        "CASE WHEN byte_size IS NOT NULL AND byte_size > 0 THEN byte_size ELSE LENGTH(CAST(text AS BLOB)) END"
        if "byte_size" in cols
        else "LENGTH(CAST(text AS BLOB))"
    )
    conn.execute(
        f"""INSERT INTO roundtable_turns_v3_new(
                id, roundtable_id, seq, round_number, actor, role, stance, text, reply_to,
                on_behalf_of, mentions_json, target_actors_json, approval_state,
                approved_by, approved_at, redacted, excluded_from_context,
                text_gzip, byte_size, request_key, created_at
            )
            SELECT
                id, roundtable_id, seq, round_number, actor, role, stance, text, reply_to,
                {on_behalf_expr},
                {mentions_expr},
                {targets_expr},
                {approval_expr},
                {approved_by_expr},
                {approved_at_expr},
                {redacted_expr},
                {excluded_expr},
                {gzip_expr},
                {byte_size_expr},
                request_key, created_at
            FROM roundtable_turns
            ORDER BY seq ASC"""
    )
    conn.execute("DROP TABLE roundtable_turns")
    conn.execute("ALTER TABLE roundtable_turns_v3_new RENAME TO roundtable_turns")


def setup(store):
    """Idempotently verify or migrate V1/V2/V3 roundtable schema safely under PRAGMA foreign_keys=ON."""
    with closing(store._connect()) as probe_conn:
        if _schema_is_current(probe_conn):
            return
    with _MIGRATION_LOCK:
        with closing(store._connect()) as conn:
            if _schema_is_current(conn):
                return
            # SQLite requires PRAGMA foreign_keys=OFF OUTSIDE BEGIN IMMEDIATE to rebuild tables
            # with self-referencing foreign keys (roundtable_turns.reply_to).
            conn.execute("PRAGMA foreign_keys=OFF")
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(_CREATE_ROUNDTABLES_SQL)
                    for col, ddl in _ROUNDTABLES_V3_COLUMNS:
                        _ensure_column(conn, "roundtables", col, ddl)
                    _rebuild_participants_table(conn)
                    _rebuild_turns_table(conn)
                    for ddl in _AUX_TABLE_DDLS:
                        conn.execute(ddl)
                    for idx_ddl in _INDEX_DDLS:
                        conn.execute(idx_ddl)
                    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
                    if fk_issues:
                        raise RuntimeError(f"Roundtable schema migration foreign_key_check failed: {fk_issues[:5]}")
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.execute("PRAGMA foreign_keys=ON")


def _row_get(row, key, default=None):
    try:
        val = row[key]
        return default if val is None else val
    except (KeyError, IndexError, TypeError):
        return default


def _is_active_participant(parts, actor):
    for p in parts or ():
        if p["actor"] == actor and _row_get(p, "status", "active") == "active":
            return p
    return None


def _is_byoa_identity(ident):
    if not isinstance(ident, dict):
        return False
    return ident.get("member_kind") == "byoa_agent" or bool(ident.get("principal_actor"))


def _is_legacy_owner_only_coordinator(store, actor, row, identity):
    """Legacy V1/V2 compatibility: owner's in-scope coordinator may facilitate owner_only rooms.
    Strictly disabled for all `visibility == 'multi_human'` rooms (zero-trust active-seat-only)."""
    if row is None or not identity:
        return False
    if _row_get(row, "visibility", "owner_only") != "owner_only":
        return False
    if row["moderator"] != store.owner_id:
        return False
    if not store._is_coordinator(actor):
        return False
    return row["scope"] in (identity.get("scopes") or ())


def _can_access_roundtable(store, conn, actor, row, parts):
    """Room-scoped zero-trust capability check: an active seat grants access bypassing project scopes."""
    identity = store.identities.get(actor)
    if not identity:
        return False
    try:
        if conn is not None:
            store.require_grant(conn, actor, identity)
        else:
            store.check_access(actor)
    except Fault:
        return False
    if _is_active_participant(parts, actor) is not None:
        return True
    return _is_legacy_owner_only_coordinator(store, actor, row, identity)


def _load_seat(conn, rt_id, actor, *, row=None, parts=None):
    if parts is not None:
        return _is_active_participant(parts, actor)
    if isinstance(row, dict) and isinstance(row.get("participants"), list):
        return _is_active_participant(row["participants"], actor)
    if conn is not None:
        p = conn.execute(
            "SELECT * FROM roundtable_participants WHERE roundtable_id=? AND actor=? AND status='active'",
            (rt_id, actor),
        ).fetchone()
        return p
    return None


def _can_facilitate(store, actor, row, *, conn=None, parts=None):
    """Return True for an active moderator, an explicitly seated active coordinator, the active human owner
    on a coordinator-moderated roundtable, or (legacy owner_only only) the owner's in-scope coordinator.
    Uninvited coordinators are strictly denied on all `multi_human` roundtables."""
    identity = store.identities.get(actor)
    if not identity:
        return False
    try:
        if conn is not None:
            store.require_grant(conn, actor, identity)
        else:
            store.check_access(actor)
    except Fault:
        return False

    rt_id = row["id"] if row is not None else None
    if conn is None and parts is None and not (isinstance(row, dict) and "participants" in row) and rt_id:
        with closing(store._connect()) as tmp_conn:
            seat = _load_seat(tmp_conn, rt_id, actor)
    else:
        seat = _load_seat(conn, rt_id, actor, row=row, parts=parts)
    if seat is None:
        return _is_legacy_owner_only_coordinator(store, actor, row, identity)
    if seat["role"] == "moderator" or actor == row["moderator"]:
        return True
    if store._is_coordinator(actor):
        return True
    if actor == store.owner_id and seat["role"] == "human" and store._is_coordinator(row["moderator"]):
        return True
    return False


def _can_command_ai(store, actor, row, *, conn=None, parts=None):
    """Return True when actor is an active facilitator or an active human granted `can_command_ai`."""
    if _can_facilitate(store, actor, row, conn=conn, parts=parts):
        return True
    rt_id = row["id"] if row is not None else None
    if conn is None and parts is None and not (isinstance(row, dict) and "participants" in row) and rt_id:
        with closing(store._connect()) as tmp_conn:
            seat = _load_seat(tmp_conn, rt_id, actor)
    else:
        seat = _load_seat(conn, rt_id, actor, row=row, parts=parts)
    if seat is None:
        return False
    return seat["role"] == "human" and bool(int(_row_get(seat, "can_command_ai", 0)))


def _event_actors(parts, scope=None, server=None, *, only_actors=None):
    """Return strict allowlist of active participant actor IDs (never uninvited coordinators or removed seats)."""
    _ = (scope, server)
    if only_actors is not None:
        return sorted({str(a) for a in only_actors if a})
    actors = set()
    for p in parts or ():
        if _row_get(p, "status", "active") == "active":
            act = p["actor"]
            if act:
                actors.add(act)
    return sorted(actors)


def _emit_event(event_type, payload, server=None, *, actors=None, strict_actors=True):
    """Best-effort publish to optional SSE event bus with strict room-actor filtering."""
    server_bus = getattr(server, "event_bus", None) if server is not None else None
    try:
        from . import event_bus
    except ImportError:
        event_bus = None
    if event_bus is not None:
        pub = getattr(event_bus, "publish", None)
        if callable(pub):
            try:
                if server_bus is not None:
                    pub(event_type, payload, actors=actors, strict_actors=strict_actors, bus=server_bus)
                else:
                    pub(event_type, payload, actors=actors, strict_actors=strict_actors)
                return
            except TypeError:
                try:
                    if server_bus is not None:
                        pub(event_type, payload, actors=actors, bus=server_bus)
                    else:
                        pub(event_type, payload, actors=actors)
                    return
                except TypeError:
                    try:
                        pub(event_type, payload)
                        return
                    except Exception:
                        return
                except Exception:
                    return
            except Exception:
                return
    if server_bus is not None and hasattr(server_bus, "publish"):
        try:
            server_bus.publish(event_type, payload, actors=actors, strict_actors=strict_actors)
        except TypeError:
            try:
                server_bus.publish(event_type, payload)
            except Exception:
                pass
        except Exception:
            pass


def _clean(value, label):
    if PRIVATE_MATERIAL.search(value):
        raise Fault(400, f"{label} 含私人凭据或敏感标记，不能进入圆桌共享空间")
    return value


def _req_key(data):
    val = (data or {}).get("key")
    if val is None or val == "":
        return uid()
    if not isinstance(val, str) or not val.strip() or len(val) > MAX_KEY_LEN:
        raise Fault(400, f"key 须为 1-{MAX_KEY_LEN} 字字符串")
    return val.strip()


def _parse_bool_flag(data, field, default):
    if field not in data or data[field] is None:
        return bool(default)
    val = data[field]
    if isinstance(val, bool):
        return val
    if type(val) is int and val in (0, 1):
        return bool(val)
    raise Fault(400, f"{field} 须为布尔值")


def _validate_large_text(data, field, *, required=True, preserve_whitespace=False):
    val = data.get(field, "")
    if val is None:
        val = ""
    if not isinstance(val, str):
        raise Fault(400, f"字段 {field} 须为字符串")
    stripped = val.strip()
    if required and not stripped:
        raise Fault(400, f"字段 {field} 不能为空")
    if not stripped:
        return ""
    effective = val if preserve_whitespace else stripped
    if len(effective.encode("utf-8")) > MAX_UNCOMPRESSED_TEXT_BYTES:
        limit_mb = MAX_UNCOMPRESSED_TEXT_BYTES // (1024 * 1024)
        raise Fault(400, f"字段 {field} 超过 {limit_mb} MiB 防过载上限，请拆分为多张上下文卡片")
    return _clean(effective, field)


def _validate_materials(items):
    """Legacy inline materials validator (keeps strict 16 KiB limit for V1/V2 API compatibility)."""
    if items is None:
        return [], "[]", 0
    if not isinstance(items, list) or len(items) > MAX_MATERIALS:
        raise Fault(400, f"materials 须为最多 {MAX_MATERIALS} 条只读材料列表")
    cleaned = []
    total_bytes = 0
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.keys() - {"source", "text"}:
            raise Fault(400, f"materials[{idx}] 仅允许 source 与 text")
        source = _clean(string(item, "source", required=True, limit=120), f"materials[{idx}].source")
        text = _clean(string(item, "text", required=True, limit=MAX_MATERIAL_BYTES), f"materials[{idx}].text")
        total_bytes += len(text.encode("utf-8"))
        if total_bytes > MAX_MATERIAL_BYTES:
            raise Fault(400, "圆桌共享只读材料总计超过 16 KiB 上限，请节选公开材料")
        cleaned.append({"source": source, "text": text})
    return cleaned, as_json(cleaned), total_bytes


def _validate_humans(store, actor, raw_humans):
    if raw_humans is None:
        return []
    if not isinstance(raw_humans, list) or len(raw_humans) > MAX_HUMANS:
        raise Fault(400, f"humans 须为最多 {MAX_HUMANS} 位人类协作者列表")
    humans = []
    seen = set()
    for idx, entry in enumerate(raw_humans):
        can_cmd = False
        if isinstance(entry, str):
            member = entry.strip()
        elif isinstance(entry, dict):
            if entry.keys() - {"actor", "can_command_ai"}:
                raise Fault(400, f"humans[{idx}] 仅允许 actor 与 can_command_ai")
            raw_actor = entry.get("actor")
            if not isinstance(raw_actor, str) or not raw_actor.strip():
                raise Fault(400, f"humans[{idx}].actor 标识无效")
            member = raw_actor.strip()
            can_cmd = _parse_bool_flag(entry, "can_command_ai", False)
        else:
            raise Fault(400, f"humans[{idx}] 格式无效")
        if not member:
            raise Fault(400, f"humans[{idx}] 人类成员标识无效")
        if member == actor or member in seen:
            raise Fault(400, "人类协作者不能重复或与主持人相同")
        ident = store.identities.get(member)
        if not ident or ident.get("role") != "user" or is_archived(ident):
            raise Fault(404, f"找不到可参与圆桌的人类协作者：{member}")
        seen.add(member)
        humans.append({"actor": member, "can_command_ai": can_cmd})
    return humans


def _validate_participants(store, actor, scope, raw_participants, *, allow_empty=False, human_actors=()):
    if raw_participants is None:
        if allow_empty:
            return []
        raise Fault(400, f"圆桌需要 1 至 {MAX_AI_PARTICIPANTS} 位 AI 参与成员")
    if not isinstance(raw_participants, list):
        raise Fault(400, f"圆桌需要 1 至 {MAX_AI_PARTICIPANTS} 位 AI 参与成员")
    if len(raw_participants) > MAX_AI_PARTICIPANTS or (not allow_empty and len(raw_participants) < 1):
        raise Fault(400, f"圆桌需要 1 至 {MAX_AI_PARTICIPANTS} 位 AI 参与成员")

    valid_humans = set(human_actors)
    if store._identity(actor).get("role") == "user":
        valid_humans.add(actor)

    ai_members = []
    seen = set()
    for idx, entry in enumerate(raw_participants):
        principal_actor = None
        agent_mode = None
        speak_policy = "direct"
        if isinstance(entry, str):
            member = entry.strip()
            seat_role = "participant"
        elif isinstance(entry, dict):
            if entry.keys() - {"actor", "seat_role", "agent_mode", "speak_policy", "principal_actor"}:
                raise Fault(400, f"participants[{idx}] 仅允许 actor、seat_role、agent_mode、speak_policy 与 principal_actor")
            raw_actor = entry.get("actor")
            if not isinstance(raw_actor, str) or not raw_actor.strip():
                raise Fault(400, f"participants[{idx}].actor 标识无效")
            member = raw_actor.strip()
            raw_role = entry.get("seat_role", "participant")
            if raw_role is None or raw_role == "":
                seat_role = "participant"
            elif isinstance(raw_role, str) and raw_role.strip() in SEAT_ROLES:
                seat_role = raw_role.strip()
            else:
                raise Fault(400, f"participants[{idx}].seat_role 须属于 {sorted(SEAT_ROLES)}")
            raw_mode = entry.get("agent_mode")
            if raw_mode is not None and raw_mode != "":
                if not isinstance(raw_mode, str) or raw_mode not in AGENT_MODES:
                    raise Fault(400, f"participants[{idx}].agent_mode 须属于 {sorted(AGENT_MODES)}")
                agent_mode = raw_mode
            raw_sp = entry.get("speak_policy", "direct")
            if not isinstance(raw_sp, str) or raw_sp not in SPEAK_POLICIES:
                raise Fault(400, f"participants[{idx}].speak_policy 须属于 {sorted(SPEAK_POLICIES)}")
            speak_policy = raw_sp
            raw_principal = entry.get("principal_actor")
            if raw_principal is not None and raw_principal != "":
                if not isinstance(raw_principal, str) or not raw_principal.strip():
                    raise Fault(400, f"participants[{idx}].principal_actor 无效")
                principal_actor = raw_principal.strip()
        else:
            raise Fault(400, "参与成员标识无效")

        if not member:
            raise Fault(400, "参与成员标识无效")
        if member == actor or member in seen or member in valid_humans:
            raise Fault(400, "参与成员不能重复或与主持人/人类协作者相同")
        ident = store.identities.get(member)
        if not ident or ident.get("role") != "agent" or is_archived(ident):
            raise Fault(404, f"找不到可参与圆桌的 Agent 成员：{member}")

        is_byoa = _is_byoa_identity(ident)
        if not principal_actor and ident.get("principal_actor"):
            principal_actor = ident["principal_actor"]
        if agent_mode is None:
            agent_mode = "byoa_mcp" if (is_byoa or principal_actor) else "host_local"

        if not is_byoa and scope not in ident.get("scopes", []):
            raise Fault(403, f"成员 {member} 不在范围 {scope} 的授权内")
        if principal_actor and principal_actor not in valid_humans:
            raise Fault(400, f"BYOA 席位 {member} 指定的归属人类 {principal_actor} 未在本圆桌人类名单中")
        seen.add(member)
        ai_members.append({
            "actor": member,
            "seat_role": seat_role,
            "principal_actor": principal_actor,
            "agent_mode": agent_mode,
            "speak_policy": speak_policy,
        })
    return ai_members


def _validate_project_bindings(items):
    if items is None:
        return [], "[]"
    if not isinstance(items, list) or len(items) > MAX_PROJECT_BINDINGS:
        raise Fault(400, f"project_bindings 须为最多 {MAX_PROJECT_BINDINGS} 个绑定项目的列表")
    cleaned = []
    seen = set()
    for idx, item in enumerate(items):
        if isinstance(item, str):
            alias = item.strip()
            branch = ""
        elif isinstance(item, dict):
            if item.keys() - {"alias", "branch"}:
                raise Fault(400, f"project_bindings[{idx}] 仅允许 alias 与 branch")
            alias = string(item, "alias", required=True, limit=80)
            branch = string(item, "branch", required=False, limit=120)
        else:
            raise Fault(400, f"project_bindings[{idx}] 格式无效")
        if not alias or not PROJECT_ALIAS_RE.fullmatch(alias):
            raise Fault(400, f"project_bindings[{idx}].alias 项目别名格式无效")
        _clean(alias, f"project_bindings[{idx}].alias")
        if branch:
            _clean(branch, f"project_bindings[{idx}].branch")
            if ".." in branch or not BRANCH_RE.fullmatch(branch):
                raise Fault(400, f"project_bindings[{idx}].branch 分支名格式无效")
        key = alias.casefold()
        if key in seen:
            raise Fault(400, f"绑定项目重复：{alias}")
        seen.add(key)
        cleaned.append({"alias": alias, "branch": branch})
    return cleaned, as_json(cleaned)


def _pull_project_memory_snapshot(conn, scope, bindings, *, remaining_bytes):
    """Auto-pull clean project_memory entries for bound projects within an independent byte budget."""
    if not bindings or remaining_bytes < 128:
        return [], "[]"
    aliases = [b["alias"] for b in bindings]
    placeholders = ",".join("?" for _ in aliases)
    try:
        rows = conn.execute(
            f"SELECT id,scope,project,source_handoff_id,author,kind,summary,ref,created_at "
            f"FROM project_memory WHERE scope=? AND project IN ({placeholders}) "
            f"ORDER BY created_at DESC LIMIT 32",
            [scope, *aliases],
        ).fetchall()
    except Exception:
        return [], "[]"

    snapshot = []
    used = 2  # "[]"
    for r in rows:
        summary = (r["summary"] or "").strip()
        ref = (r["ref"] or "").strip()
        if not summary:
            continue
        if PRIVATE_MATERIAL.search(summary) or (ref and PRIVATE_MATERIAL.search(ref)):
            continue
        entry = {
            "id": r["id"],
            "project": r["project"],
            "kind": r["kind"],
            "summary": summary[:600],
            "ref": ref[:200],
            "author": r["author"],
            "created_at": r["created_at"],
        }
        entry_bytes = len(as_json(entry).encode("utf-8")) + 1
        if used + entry_bytes > remaining_bytes:
            break
        snapshot.append(entry)
        used += entry_bytes
    return snapshot, as_json(snapshot)


def _load_roundtable(conn, rt_id):
    row = conn.execute("SELECT * FROM roundtables WHERE id=?", (rt_id,)).fetchone()
    if row is None:
        raise Fault(404, "找不到该圆桌讨论")
    participants = conn.execute(
        "SELECT * FROM roundtable_participants WHERE roundtable_id=? ORDER BY seat",
        (rt_id,),
    ).fetchall()
    turns = conn.execute(
        "SELECT * FROM roundtable_turns WHERE roundtable_id=? ORDER BY seq",
        (rt_id,),
    ).fetchall()
    links = conn.execute(
        "SELECT * FROM roundtable_links WHERE roundtable_id=? ORDER BY created_at",
        (rt_id,),
    ).fetchall()
    verifications = conn.execute(
        "SELECT * FROM roundtable_verifications WHERE roundtable_id=? ORDER BY created_at",
        (rt_id,),
    ).fetchall()
    return row, participants, turns, links, verifications


def _load_extended(conn, rt_id):
    cards = conn.execute(
        """SELECT id, roundtable_id, owner_actor, source_node, project_alias, branch_ref, commit_head,
                  title, summary, byte_size, (content_gzip IS NOT NULL) AS is_compressed,
                  pinned, withdrawn_at, withdrawn_by, created_at, updated_at
           FROM roundtable_context_cards
           WHERE roundtable_id=?
           ORDER BY pinned DESC, created_at ASC""",
        (rt_id,),
    ).fetchall()
    compactions = conn.execute(
        """SELECT id, roundtable_id, seq_from, seq_to, summary_json,
                  source_bytes, compacted_bytes, strategy, created_at
           FROM roundtable_compactions
           WHERE roundtable_id=?
           ORDER BY seq_from ASC, seq_to ASC""",
        (rt_id,),
    ).fetchall()
    signoffs = conn.execute(
        """SELECT roundtable_id, conclusion_revision, actor, decision,
                  dissent_text, reserved_points_json, signature, signed_at
           FROM roundtable_signoffs
           WHERE roundtable_id=?
           ORDER BY conclusion_revision ASC, actor ASC""",
        (rt_id,),
    ).fetchall()
    return cards, compactions, signoffs


def _serialize_card_index(c):
    withdrawn = bool(_row_get(c, "withdrawn_at", None))
    is_compressed = bool(_row_get(c, "is_compressed", False) or _row_get(c, "content_gzip", None) is not None)
    return {
        "id": c["id"],
        "roundtable_id": c["roundtable_id"],
        "owner_actor": c["owner_actor"],
        "source_node": _row_get(c, "source_node", ""),
        "project_alias": _row_get(c, "project_alias", ""),
        "branch_ref": _row_get(c, "branch_ref", ""),
        "commit_head": _row_get(c, "commit_head", ""),
        "title": c["title"],
        "summary": "[已撤回]" if withdrawn else _row_get(c, "summary", ""),
        "byte_size": int(_row_get(c, "byte_size", 0)),
        "compressed": is_compressed,
        "pinned": False if withdrawn else bool(_row_get(c, "pinned", 0)),
        "withdrawn": withdrawn,
        "withdrawn_at": _row_get(c, "withdrawn_at", None),
        "withdrawn_by": _row_get(c, "withdrawn_by", None),
        "created_at": c["created_at"],
        "updated_at": _row_get(c, "updated_at", c["created_at"]),
    }


def _serialize_turn(t):
    redacted = bool(int(_row_get(t, "redacted", 0)))
    if redacted:
        rendered_text = "[该发言已脱敏折叠]"
    else:
        rendered_text = decode_large_text(t["text"], _row_get(t, "text_gzip", None))
    mentions_raw = _row_get(t, "mentions_json", "[]")
    targets_raw = _row_get(t, "target_actors_json", "[]")
    try:
        mentions = json.loads(mentions_raw) if isinstance(mentions_raw, str) else list(mentions_raw)
    except Exception:
        mentions = []
    try:
        targets = json.loads(targets_raw) if isinstance(targets_raw, str) else list(targets_raw)
    except Exception:
        targets = []
    bsize = int(_row_get(t, "byte_size", 0))
    if bsize <= 0 and not redacted:
        bsize = len(rendered_text.encode("utf-8"))
    return {
        "id": t["id"],
        "seq": t["seq"],
        "round_number": t["round_number"],
        "actor": t["actor"],
        "role": t["role"],
        "stance": t["stance"],
        "text": rendered_text,
        "reply_to": t["reply_to"],
        "on_behalf_of": _row_get(t, "on_behalf_of", None),
        "mentions": mentions,
        "target_actors": targets,
        "approval_state": _row_get(t, "approval_state", "published"),
        "approved_by": _row_get(t, "approved_by", None),
        "approved_at": _row_get(t, "approved_at", None),
        "redacted": redacted,
        "excluded_from_context": bool(int(_row_get(t, "excluded_from_context", 0))),
        "byte_size": bsize,
        "created_at": t["created_at"],
    }


def _serialize_compaction(c):
    raw = _row_get(c, "summary_json", "{}")
    try:
        summary = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        summary = {"overview": str(raw)}
    return {
        "id": c["id"],
        "roundtable_id": c["roundtable_id"],
        "seq_from": int(c["seq_from"]),
        "seq_to": int(c["seq_to"]),
        "summary": summary,
        "source_bytes": int(_row_get(c, "source_bytes", 0)),
        "compacted_bytes": int(_row_get(c, "compacted_bytes", 0)),
        "strategy": _row_get(c, "strategy", "extractive_structured"),
        "created_at": c["created_at"],
    }


def _serialize_signoff(s):
    rp_raw = _row_get(s, "reserved_points_json", "[]")
    try:
        rp = json.loads(rp_raw) if isinstance(rp_raw, str) else list(rp_raw)
    except Exception:
        rp = []
    return {
        "roundtable_id": s["roundtable_id"],
        "conclusion_revision": int(s["conclusion_revision"]),
        "actor": s["actor"],
        "decision": s["decision"],
        "dissent_text": _row_get(s, "dissent_text", ""),
        "reserved_points": rp,
        "signature": _row_get(s, "signature", None),
        "signed_at": _row_get(s, "signed_at", None),
    }


def _active_human_actors(participants, store=None):
    humans = []
    for p in participants or ():
        if _row_get(p, "status", "active") != "active":
            continue
        role = p["role"]
        kind = _row_get(p, "actor_kind", "human" if role in ("moderator", "human") else "agent")
        if role not in ("moderator", "human") or kind != "human":
            continue
        act = p["actor"]
        if store is not None:
            ident = store.identities.get(act)
            if not ident or ident.get("role") != "user":
                continue
        humans.append(act)
    return humans


def _compute_signoff_summary(row, participants, signoffs, store=None):
    cur_rev = int(_row_get(row, "conclusion_revision", 0))
    policy = _row_get(row, "signoff_policy", "all_active_humans")
    has_draft = bool(_row_get(row, "draft_conclusion_json", None))
    active_humans = _active_human_actors(participants, store=store)
    by_actor = {}
    for s in signoffs or ():
        if int(s["conclusion_revision"]) == cur_rev:
            by_actor[s["actor"]] = s["decision"]
    current = {}
    counts = {"signed": 0, "reserved": 0, "objected": 0, "pending": 0, "stale": 0}
    for h in active_humans:
        dec = by_actor.get(h, "pending") if cur_rev > 0 else "pending"
        current[h] = dec
        if dec in counts:
            counts[dec] += 1
    pending_signoff = cur_rev > 0 and has_draft and row["status"] not in {"converged", "closed"}
    if not pending_signoff or not active_humans:
        ready = False
    elif policy == "all_active_humans":
        ready = all(current.get(h) in {"signed", "reserved"} for h in active_humans)
    else:
        ready = True
    return {
        "revision": cur_rev,
        "policy": policy,
        "active_humans": active_humans,
        "current": current,
        "counts": counts,
        "ready_to_finalize": ready,
        "pending_signoff": pending_signoff,
    }


def _safe_executor_status(rt_id):
    try:
        from . import roundtable_orchestrator

        fn = getattr(roundtable_orchestrator, "get_executor_status", None)
        if callable(fn):
            res = fn(rt_id)
            if isinstance(res, dict):
                return res
    except Exception:
        pass
    return {"running": False, "state": "idle"}


def _serialize(
    row,
    participants,
    turns=None,
    links=None,
    verifications=None,
    *,
    cards=None,
    compactions=None,
    signoffs=None,
    viewer=None,
    store=None,
    include_executor=True,
):
    draft_raw = _row_get(row, "draft_conclusion_json", None)
    data = {
        "id": row["id"],
        "scope": row["scope"],
        "topic": row["topic"],
        "moderator": row["moderator"],
        "mode": _row_get(row, "mode", "manual"),
        "max_rounds": int(_row_get(row, "max_rounds", DEFAULT_MAX_ROUNDS)),
        "status": row["status"],
        "next_speaker": row["next_speaker"],
        "round_number": row["round_number"],
        "visibility": _row_get(row, "visibility", "owner_only"),
        "discussion_style": _row_get(row, "discussion_style", "roundtable"),
        "share_project_memory": bool(int(_row_get(row, "share_project_memory", 1))),
        "share_host_git": bool(int(_row_get(row, "share_host_git", 1))),
        "mention_trigger_policy": _row_get(row, "mention_trigger_policy", "moderator_only"),
        "mention_budget_per_human": int(_row_get(row, "mention_budget_per_human", 6)),
        "signoff_policy": _row_get(row, "signoff_policy", "all_active_humans"),
        "conclusion_revision": int(_row_get(row, "conclusion_revision", 0)),
        "draft_conclusion": json.loads(draft_raw) if draft_raw else None,
        "participants": [
            {
                "actor": p["actor"],
                "seat": p["seat"],
                "role": p["role"],
                "seat_role": _row_get(p, "seat_role", "moderator" if p["role"] == "moderator" else "participant"),
                "actor_kind": _row_get(
                    p, "actor_kind", "human" if p["role"] in ("moderator", "human") else "agent"
                ),
                "status": _row_get(p, "status", "active"),
                "principal_actor": _row_get(p, "principal_actor", None),
                "agent_mode": _row_get(p, "agent_mode", "host_local"),
                "speak_policy": _row_get(p, "speak_policy", "direct"),
                "can_command_ai": bool(int(_row_get(p, "can_command_ai", 1 if p["role"] == "moderator" else 0))),
                "invited_by": _row_get(p, "invited_by", None),
                "revoked_at": _row_get(p, "revoked_at", None),
                "revoked_by": _row_get(p, "revoked_by", None),
                "added_at": p["added_at"],
            }
            for p in participants
        ],
        "materials": json.loads(row["materials_json"]),
        "project_bindings": json.loads(_row_get(row, "project_bindings_json", "[]")),
        "project_context": json.loads(_row_get(row, "project_context_json", "[]")),
        "conclusion": json.loads(row["conclusion_json"]) if row["conclusion_json"] else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "concluded_at": row["concluded_at"],
    }
    if turns is not None:
        visible_turns = []
        for t in turns:
            approval_state = _row_get(t, "approval_state", "published")
            if approval_state == "pending_principal":
                if viewer is None or viewer not in {t["actor"], _row_get(t, "on_behalf_of", None)}:
                    continue
            visible_turns.append(_serialize_turn(t))
        data["turns"] = visible_turns
    if links is not None:
        data["links"] = [
            {k: lk[k] for k in ("id", "link_kind", "target_thread_id", "target_task_id",
                                "target_handoff_id", "note", "created_by", "created_at")}
            for lk in links
        ]
    if verifications is not None:
        data["verifications"] = [
            {k: v[k] for k in ("id", "roundtable_id", "project", "command", "exit_code",
                               "summary", "stdout_excerpt", "created_by", "created_at")}
            for v in verifications
        ]
    if cards is not None:
        data["context_cards"] = [_serialize_card_index(c) for c in cards]
    if compactions is not None:
        data["compactions"] = [_serialize_compaction(c) for c in compactions]
    if signoffs is not None:
        data["signoffs"] = [_serialize_signoff(s) for s in signoffs]
        data["signoff_summary"] = _compute_signoff_summary(row, participants, signoffs, store=store)
    if include_executor:
        data["executor_status"] = _safe_executor_status(row["id"])
    return data


def load_layered_context_inputs(store, rt_id, *, auto_compact=True):
    """Load full lossless cards, rolling compactions, and turns for orchestrator 3-tier prompt assembly."""
    setup(store)
    with closing(store._connect()) as conn:
        if auto_compact:
            conn.execute("BEGIN IMMEDIATE")
            try:
                maybe_compact_turns(conn, rt_id)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        cards = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM roundtable_context_cards WHERE roundtable_id=? ORDER BY pinned DESC, created_at ASC",
                (rt_id,),
            ).fetchall()
        ]
        compactions = [
            _serialize_compaction(r)
            for r in conn.execute(
                "SELECT * FROM roundtable_compactions WHERE roundtable_id=? ORDER BY seq_from ASC, seq_to ASC",
                (rt_id,),
            ).fetchall()
        ]
        turns = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM roundtable_turns WHERE roundtable_id=? ORDER BY seq ASC",
                (rt_id,),
            ).fetchall()
        ]
    return {"cards": cards, "compactions": compactions, "turns": turns}


def mark_signoffs_stale(conn, rt_id, now=None):
    """Mark all previously signed/reserved sign-offs for the active draft revision as stale."""
    _ = now
    row = conn.execute(
        "SELECT status, conclusion_revision, draft_conclusion_json FROM roundtables WHERE id=?",
        (rt_id,),
    ).fetchone()
    if row is None or row["status"] in {"converged", "closed"}:
        return 0
    rev = int(_row_get(row, "conclusion_revision", 0))
    if rev <= 0 or not _row_get(row, "draft_conclusion_json", None):
        return 0
    cur = conn.execute(
        """UPDATE roundtable_signoffs
           SET decision='stale'
           WHERE roundtable_id=? AND conclusion_revision=? AND decision IN ('signed', 'reserved')""",
        (rt_id, rev),
    )
    return cur.rowcount


def _parse_mentions_and_targets(text, raw_mentions, raw_targets, parts, *, self_actor):
    active_actors = {
        p["actor"] for p in parts if _row_get(p, "status", "active") == "active"
    }
    ordered_mentions = []
    seen_m = set()

    def _add_mention(val):
        if val in active_actors and val != self_actor and val not in seen_m:
            seen_m.add(val)
            ordered_mentions.append(val)

    for m in MENTION_RE.findall(text or ""):
        _add_mention(m)
    for item in raw_mentions or ():
        _add_mention(item)

    ordered_targets = []
    seen_t = set()
    for item in raw_targets or ():
        if item in active_actors and item != self_actor and item not in seen_t:
            seen_t.add(item)
            ordered_targets.append(item)
            _add_mention(item)
    if not ordered_targets:
        ordered_targets = list(ordered_mentions)
    return ordered_mentions[:MAX_MENTIONS_PER_TURN], ordered_targets[:MAX_MENTIONS_PER_TURN]


def _validate_actor_name_list(data, field):
    raw = data.get(field)
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_MENTIONS_PER_TURN:
        raise Fault(400, f"{field} 须为最多 {MAX_MENTIONS_PER_TURN} 项成员标识列表")
    out = []
    for idx, x in enumerate(raw):
        if not isinstance(x, str) or not x.strip() or len(x.strip()) > 64:
            raise Fault(400, f"{field}[{idx}] 成员标识无效")
        out.append(x.strip())
    return out


def _advance_ai_turn_state(conn, rt_id, parts, actor, round_no, current_next):
    """Advance next_speaker and round_number by actual published AI turn count in the current round."""
    ai_seats = [
        p["actor"]
        for p in parts
        if p["role"] == "participant" and _row_get(p, "status", "active") == "active"
    ]
    if not ai_seats:
        return None, round_no
    if actor in ai_seats:
        next_speaker = ai_seats[(ai_seats.index(actor) + 1) % len(ai_seats)]
    else:
        next_speaker = current_next if current_next in ai_seats else ai_seats[0]
    published_in_round = conn.execute(
        """SELECT count(*) FROM roundtable_turns
           WHERE roundtable_id=? AND round_number=? AND role='participant' AND approval_state='published'""",
        (rt_id, round_no),
    ).fetchone()[0]
    next_round = round_no + 1 if published_in_round >= len(ai_seats) else round_no
    return next_speaker, next_round


def _derive_invite_code(state_dir, invite_id):
    """Derive deterministic 16-char CODE_ALPHABET invite code via HMAC (no plaintext stored in DB)."""
    if state_dir is not None:
        pairing_dir = ensure_private_dir(state_dir / "pairing", parents=True, exist_ok=True)
        key_path = pairing_dir / "roundtable-invite-signing.key"
        if not key_path.exists():
            create_once(key_path, secrets.token_hex(32))
        secret = bytes.fromhex(key_path.read_text(encoding="ascii").strip())
        if len(secret) != 32:
            raise ValueError("圆桌邀请签发密钥无效")
        mac = hmac.digest(secret, ("relaydesk-rt-invite-v1/" + invite_id).encode("ascii"), "sha256")
        raw = "".join(CODE_ALPHABET[b % len(CODE_ALPHABET)] for b in mac[:16])
    else:
        raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(16))
    return raw


def _invite_code_hash(raw_code):
    return hashlib.sha256(("rt-invite-v1/" + raw_code).encode("ascii")).hexdigest()


def _format_invite_code(raw_code):
    return "-".join(raw_code[i : i + 4] for i in range(0, 16, 4))


def create_roundtable(store, actor, data, *, server=None):
    setup(store)
    handoff_ledger.setup(store)
    store.check_access(actor)
    if actor != store.owner_id and not store._is_coordinator(actor):
        raise Fault(403, "圆桌仅可由机主或授权统筹官主持发起")
    allowed = {
        "topic", "scope", "participants", "humans", "materials", "project_bindings",
        "mode", "max_rounds", "key",
        "visibility", "discussion_style",
        "share_project_memory", "share_host_git",
        "mention_trigger_policy", "mention_budget_per_human",
        "signoff_policy",
    }
    if data.keys() - allowed:
        raise Fault(400, "创建圆桌包含未允许字段")
    topic = _clean(string(data, "topic", required=True, limit=400), "topic")
    actor_ident = store._identity(actor)
    actor_scopes = set(actor_ident.get("scopes") or ())
    if not actor_scopes:
        raise Fault(403, "发起者无可用项目范围权限")
    scope = string(data, "scope", required=False, limit=64) or sorted(actor_scopes)[0]
    if scope not in actor_scopes:
        raise Fault(403, "发起者不具备该范围权限")

    raw_humans = data.get("humans")
    raw_visibility = data.get("visibility")
    if raw_visibility is None or raw_visibility == "":
        visibility = "multi_human" if raw_humans else "owner_only"
    elif isinstance(raw_visibility, str) and raw_visibility in VISIBILITIES:
        visibility = raw_visibility
    else:
        raise Fault(400, f"visibility 须属于 {sorted(VISIBILITIES)}")

    if visibility == "owner_only" and raw_humans:
        raise Fault(400, "单人圆桌（owner_only）不能直接添加人类协作者，请将 visibility 设为 multi_human")

    humans = _validate_humans(store, actor, raw_humans) if visibility == "multi_human" else []
    allow_empty_ai = visibility == "multi_human" and len(humans) > 0
    ai_members = _validate_participants(
        store,
        actor,
        scope,
        data.get("participants"),
        allow_empty=allow_empty_ai,
        human_actors=[h["actor"] for h in humans],
    )
    _, materials_json, _materials_bytes = _validate_materials(data.get("materials"))
    bindings, bindings_json = _validate_project_bindings(data.get("project_bindings"))

    mode = data.get("mode", "manual")
    if not isinstance(mode, str) or mode not in MODES:
        raise Fault(400, f"mode 须属于 {sorted(MODES)}")
    max_rounds = data.get("max_rounds", DEFAULT_MAX_ROUNDS)
    if type(max_rounds) is not int or not (MIN_MAX_ROUNDS <= max_rounds <= MAX_MAX_ROUNDS):
        raise Fault(400, f"max_rounds 须为 {MIN_MAX_ROUNDS} 至 {MAX_MAX_ROUNDS} 的整数")

    default_style = "hybrid" if visibility == "multi_human" else "roundtable"
    discussion_style = data.get("discussion_style", default_style)
    if not isinstance(discussion_style, str) or discussion_style not in DISCUSSION_STYLES:
        raise Fault(400, f"discussion_style 须属于 {sorted(DISCUSSION_STYLES)}")

    default_share = visibility == "owner_only"
    share_project_memory = _parse_bool_flag(data, "share_project_memory", default_share)
    share_host_git = _parse_bool_flag(data, "share_host_git", default_share)

    mention_trigger_policy = data.get("mention_trigger_policy", "moderator_only")
    if not isinstance(mention_trigger_policy, str) or mention_trigger_policy not in MENTION_TRIGGER_POLICIES:
        raise Fault(400, f"mention_trigger_policy 须属于 {sorted(MENTION_TRIGGER_POLICIES)}")

    mention_budget_per_human = data.get("mention_budget_per_human", 6)
    if type(mention_budget_per_human) is not int or not (0 <= mention_budget_per_human <= 100):
        raise Fault(400, "mention_budget_per_human 须为 0 至 100 的整数")

    signoff_policy = data.get("signoff_policy", "all_active_humans")
    if not isinstance(signoff_policy, str) or signoff_policy not in SIGNOFF_POLICIES:
        raise Fault(400, f"signoff_policy 须属于 {sorted(SIGNOFF_POLICIES)}")

    req_key = _req_key(data)

    # Auto-seat host human owner when an AI coordinator convenes a roundtable on the Hub
    # (preserves human sign-off capability without granting uninvited owner backdoor access).
    auto_owner_human = False
    if (
        actor != store.owner_id
        and store._is_coordinator(actor)
        and store.owner_id
        and store.owner_id in store.identities
        and not is_archived(store.identities[store.owner_id])
        and all(h["actor"] != store.owner_id for h in humans)
    ):
        auto_owner_human = True

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        store.require_grant(conn, actor, actor_ident)
        if auto_owner_human:
            store.require_grant(conn, store.owner_id, store.identities[store.owner_id])
        for h in humans:
            store.require_grant(conn, h["actor"], store.identities[h["actor"]])
        for member in ai_members:
            store.require_grant(conn, member["actor"], store.identities[member["actor"]])

        existing = conn.execute(
            "SELECT id FROM roundtables WHERE moderator=? AND request_key=?",
            (actor, req_key),
        ).fetchone()
        if existing is not None:
            row, parts, turns, links, vers = _load_roundtable(conn, existing["id"])
            cards, comps, signoffs = _load_extended(conn, existing["id"])
            conn.execute("COMMIT")
            return _serialize(
                row, parts, turns, links, vers,
                cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
            )

        if share_project_memory:
            _, project_context_json = _pull_project_memory_snapshot(
                conn, scope, bindings, remaining_bytes=MAX_PROJECT_CONTEXT_BYTES
            )
        else:
            project_context_json = "[]"

        local_ai = [m["actor"] for m in ai_members if m["agent_mode"] == "host_local"]
        first_speaker = local_ai[0] if local_ai else (ai_members[0]["actor"] if ai_members else None)

        rt_id = uid()
        now = timestamp()
        conn.execute(
            """INSERT INTO roundtables(
                id, scope, topic, moderator, materials_json, project_bindings_json, project_context_json,
                mode, max_rounds, status, next_speaker, round_number,
                visibility, discussion_style, share_project_memory, share_host_git,
                mention_trigger_policy, mention_budget_per_human, signoff_policy,
                conclusion_revision, draft_conclusion_json,
                request_key, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,'open',?,1,?,?,?,?,?,?,?,0,NULL,?,?,?)""",
            (
                rt_id, scope, topic, actor, materials_json, bindings_json, project_context_json,
                mode, max_rounds, first_speaker,
                visibility, discussion_style, int(share_project_memory), int(share_host_git),
                mention_trigger_policy, mention_budget_per_human, signoff_policy,
                req_key, now, now,
            ),
        )
        mod_kind = "human" if actor_ident.get("role") == "user" else "agent"
        conn.execute(
            """INSERT INTO roundtable_participants(
                roundtable_id, actor, seat, role, seat_role, actor_kind, status,
                principal_actor, agent_mode, speak_policy, can_command_ai, invited_by, added_at
            ) VALUES (?,?,0,'moderator','moderator',?,'active',NULL,'host_local','direct',1,?,?)""",
            (rt_id, actor, mod_kind, actor, now),
        )
        seat_no = 1
        if auto_owner_human:
            conn.execute(
                """INSERT INTO roundtable_participants(
                    roundtable_id, actor, seat, role, seat_role, actor_kind, status,
                    principal_actor, agent_mode, speak_policy, can_command_ai, invited_by, added_at
                ) VALUES (?,?,?,'human','human','human','active',NULL,'host_local','direct',1,?,?)""",
                (rt_id, store.owner_id, seat_no, actor, now),
            )
            seat_no += 1
        for h in humans:
            conn.execute(
                """INSERT INTO roundtable_participants(
                    roundtable_id, actor, seat, role, seat_role, actor_kind, status,
                    principal_actor, agent_mode, speak_policy, can_command_ai, invited_by, added_at
                ) VALUES (?,?,?,'human','human','human','active',NULL,'host_local','direct',?,?,?)""",
                (rt_id, h["actor"], seat_no, int(h["can_command_ai"]), actor, now),
            )
            seat_no += 1
        for member in ai_members:
            conn.execute(
                """INSERT INTO roundtable_participants(
                    roundtable_id, actor, seat, role, seat_role, actor_kind, status,
                    principal_actor, agent_mode, speak_policy, can_command_ai, invited_by, added_at
                ) VALUES (?,?,?,'participant',?,'agent','active',?,?,?,0,?,?)""",
                (
                    rt_id, member["actor"], seat_no, member["seat_role"],
                    member["principal_actor"], member["agent_mode"], member["speak_policy"],
                    actor, now,
                ),
            )
            seat_no += 1

        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    _emit_event(
        "roundtable.created",
        {
            "roundtable_id": rt_id,
            "scope": scope,
            "mode": mode,
            "visibility": visibility,
            "max_rounds": max_rounds,
            "participant_count": len(ai_members),
            "human_count": len(_active_human_actors(parts, store=store)),
            "project_bindings": [b["alias"] for b in bindings],
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return result


def list_roundtables(store, actor, query=""):
    """List ONLY roundtables where `actor` holds an active seat (room-scoped zero-trust)."""
    setup(store)
    store.check_access(actor)
    params = parse_qs(query, keep_blank_values=False)
    status = (params.get("status") or ["all"])[0]
    if status != "all" and status not in STATUSES:
        raise Fault(400, "status 筛选无效")

    with closing(store._connect()) as conn:
        sql = (
            "SELECT r.* FROM roundtables r "
            "JOIN roundtable_participants p ON p.roundtable_id = r.id "
            "WHERE p.actor = ? AND p.status = 'active'"
        )
        args = [actor]
        if status != "all":
            sql += " AND r.status = ?"
            args.append(status)
        sql += " ORDER BY r.updated_at DESC LIMIT 50"
        rows = conn.execute(sql, args).fetchall()
        items = []
        for r in rows:
            rt_id = r["id"]
            parts = conn.execute(
                "SELECT * FROM roundtable_participants WHERE roundtable_id=? ORDER BY seat",
                (rt_id,),
            ).fetchall()
            turn_count = conn.execute(
                """SELECT count(*) FROM roundtable_turns
                   WHERE roundtable_id=?
                     AND (approval_state='published' OR actor=? OR on_behalf_of=?)""",
                (rt_id, actor, actor),
            ).fetchone()[0]
            link_count = conn.execute(
                "SELECT count(*) FROM roundtable_links WHERE roundtable_id=?",
                (rt_id,),
            ).fetchone()[0]
            verification_count = conn.execute(
                "SELECT count(*) FROM roundtable_verifications WHERE roundtable_id=?",
                (rt_id,),
            ).fetchone()[0]
            card_count = conn.execute(
                "SELECT count(*) FROM roundtable_context_cards WHERE roundtable_id=? AND withdrawn_at IS NULL",
                (rt_id,),
            ).fetchone()[0]
            pending_approvals = conn.execute(
                """SELECT count(*) FROM roundtable_turns
                   WHERE roundtable_id=? AND approval_state='pending_principal' AND on_behalf_of=?""",
                (rt_id, actor),
            ).fetchone()[0]
            signoffs = conn.execute(
                """SELECT roundtable_id, conclusion_revision, actor, decision,
                          dissent_text, reserved_points_json, signature, signed_at
                   FROM roundtable_signoffs
                   WHERE roundtable_id=?
                   ORDER BY conclusion_revision ASC, actor ASC""",
                (rt_id,),
            ).fetchall()
            item = _serialize(r, parts, signoffs=signoffs, viewer=actor, store=store)
            item["turn_count"] = turn_count
            item["link_count"] = link_count
            item["verification_count"] = verification_count
            item["card_count"] = card_count
            item["pending_approval_count"] = pending_approvals
            summary = item.get("signoff_summary") or {}
            item["pending_my_signoff"] = bool(
                summary.get("pending_signoff")
                and summary.get("current", {}).get(actor) in {"pending", "stale"}
            )
            item["my_turn"] = (r["status"] == "open" and r["next_speaker"] == actor)
            items.append(item)
        return {"actor": actor, "roundtables": items}


def get_roundtable(store, actor, rt_id):
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    with closing(store._connect()) as conn:
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "默认零共享：仅本圆桌在席成员可查看")
        cards, comps, signoffs = _load_extended(conn, rt_id)
        return _serialize(
            row, parts, turns, links, vers,
            cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
        )


def add_turn(store, actor, rt_id, data, *, server=None):
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    if data.keys() - {"text", "stance", "reply_to", "key", "target_actors", "mentions"}:
        raise Fault(400, "圆桌发言包含未允许字段")
    text = _validate_large_text(data, "text", required=True)
    stance = data.get("stance", "analysis")
    if not isinstance(stance, str) or stance not in STANCES:
        raise Fault(400, f"stance 须属于 {sorted(STANCES)}")
    reply_to = string(data, "reply_to", required=False, limit=64) or None
    if reply_to:
        try:
            reply_to = canonical_id(reply_to)
        except Exception as exc:
            raise Fault(400, "reply_to 须为有效发言 UUID") from exc
    raw_mentions = _validate_actor_name_list(data, "mentions")
    raw_targets = _validate_actor_name_list(data, "target_actors")
    req_key = _req_key(data)
    text_col, text_gzip, byte_size = encode_large_text(text)

    created_turn = None
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        seat = _is_active_participant(parts, actor)
        role = seat["role"]
        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        if stance == "arbitration" and not can_fac:
            raise Fault(403, "仅圆桌主持人或受邀授权统筹官可发布裁决（arbitration）")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}），不能再追加发言")
        # Free human turns: BOTH moderator AND active human may speak even when AI is paused!
        if row["status"] == "paused" and role == "participant":
            raise Fault(409, "主持人已暂停 AI 发言，等待人工调度")

        existing = conn.execute(
            "SELECT * FROM roundtable_turns WHERE roundtable_id=? AND actor=? AND request_key=?",
            (rt_id, actor, req_key),
        ).fetchone()
        if existing is not None:
            row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
            cards, comps, signoffs = _load_extended(conn, rt_id)
            conn.execute("COMMIT")
            res = _serialize(
                row, parts, turns, links, vers,
                cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
            )
            res["turn"] = _serialize_turn(existing)
            res["approval_state"] = _row_get(existing, "approval_state", "published")
            return res

        if reply_to:
            ref = conn.execute(
                "SELECT actor, on_behalf_of, approval_state FROM roundtable_turns WHERE id=? AND roundtable_id=?",
                (reply_to, rt_id),
            ).fetchone()
            if ref is None or (
                _row_get(ref, "approval_state", "published") == "pending_principal"
                and actor not in {ref["actor"], _row_get(ref, "on_behalf_of", None)}
            ):
                raise Fault(400, "引用的 reply_to 不在本圆桌内")

        mentions, targets = _parse_mentions_and_targets(
            text, raw_mentions, raw_targets, parts, self_actor=actor
        )
        principal_actor = _row_get(seat, "principal_actor", None)
        speak_policy = _row_get(seat, "speak_policy", "direct")
        if role == "participant":
            on_behalf_of = principal_actor
            if speak_policy == "human_gated" and principal_actor:
                approval_state = "pending_principal"
            else:
                approval_state = "published"
        else:
            on_behalf_of = None
            approval_state = "published"

        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM roundtable_turns WHERE roundtable_id=?",
            (rt_id,),
        ).fetchone()[0]
        now = timestamp()
        turn_id = uid()
        round_no = row["round_number"]
        final_stance = stance if (role != "moderator" or stance == "arbitration") else "moderation"
        conn.execute(
            """INSERT INTO roundtable_turns(
                id, roundtable_id, seq, round_number, actor, role, stance, text, reply_to,
                on_behalf_of, mentions_json, target_actors_json, approval_state,
                approved_by, approved_at, redacted, excluded_from_context,
                text_gzip, byte_size, request_key, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,0,0,?,?,?,?)""",
            (
                turn_id, rt_id, seq, round_no, actor, role, final_stance, text_col, reply_to,
                on_behalf_of, as_json(mentions), as_json(targets), approval_state,
                text_gzip, byte_size, req_key, now,
            ),
        )
        next_speaker = row["next_speaker"]
        next_round = round_no
        if role == "participant" and approval_state == "published":
            next_speaker, next_round = _advance_ai_turn_state(
                conn, rt_id, parts, actor, round_no, row["next_speaker"]
            )
        if approval_state == "published":
            mark_signoffs_stale(conn, rt_id, now)
            maybe_compact_turns(conn, rt_id, min_batch_turns=4)
            conn.execute(
                "UPDATE roundtables SET next_speaker=?, round_number=?, updated_at=? WHERE id=?",
                (next_speaker, next_round, now, rt_id),
            )
        created_row = conn.execute("SELECT * FROM roundtable_turns WHERE id=?", (turn_id,)).fetchone()
        created_turn = _serialize_turn(created_row)
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    result["turn"] = created_turn
    result["approval_state"] = approval_state

    if approval_state == "pending_principal":
        _emit_event(
            "roundtable.turn_pending",
            {
                "roundtable_id": rt_id,
                "turn_id": turn_id,
                "seq": seq,
                "actor": actor,
                "on_behalf_of": on_behalf_of,
                "approval_state": "pending_principal",
            },
            server=server,
            actors=_event_actors(parts, only_actors=[on_behalf_of, actor]),
            strict_actors=True,
        )
    else:
        _emit_event(
            "roundtable.turn",
            {
                "roundtable_id": rt_id,
                "turn_id": turn_id,
                "seq": seq,
                "round_number": round_no,
                "actor": actor,
                "role": role,
                "on_behalf_of": on_behalf_of,
                "stance": final_stance,
                "mentions": mentions,
                "next_speaker": next_speaker,
            },
            server=server,
            actors=_event_actors(parts),
            strict_actors=True,
        )
        # Asynchronous @mention hook ONLY for human turns (Agent-to-Agent auto-loop hard-blocked!).
        if role in ("moderator", "human") and mentions:
            try:
                from . import roundtable_orchestrator

                sched = getattr(roundtable_orchestrator, "schedule_mention_response", None)
                if callable(sched):
                    sched(store, actor, rt_id, turn_id, mentions, server=server)
            except Exception:
                pass
    return result


def approve_pending_turn(store, actor, rt_id, turn_id, *, server=None):
    """Principal owner (or active moderator) approves a `human_gated` BYOA draft turn for publication."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
        turn_id = canonical_id(turn_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 或 turn_id 格式无效") from exc

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}），不能放行草稿")
        turn = conn.execute(
            "SELECT * FROM roundtable_turns WHERE id=? AND roundtable_id=?",
            (turn_id, rt_id),
        ).fetchone()
        if turn is None:
            raise Fault(404, "找不到该圆桌发言")
        if _row_get(turn, "approval_state", "published") != "pending_principal":
            raise Fault(409, "该发言已发布，无需重复放行")
        principal = _row_get(turn, "on_behalf_of", None)
        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        if actor != principal and not can_fac:
            raise Fault(403, "仅该 BYOA 席位的归属人类或圆桌主持人可放行待审草稿")
        author_seat = _is_active_participant(parts, turn["actor"])
        if author_seat is None:
            raise Fault(409, "该席位已被撤销，无法放行其草稿")
        now = timestamp()
        conn.execute(
            """UPDATE roundtable_turns
               SET approval_state='published', approved_by=?, approved_at=?
               WHERE id=?""",
            (actor, now, turn_id),
        )
        next_speaker = row["next_speaker"]
        next_round = row["round_number"]
        if turn["role"] == "participant":
            next_speaker, next_round = _advance_ai_turn_state(
                conn, rt_id, parts, turn["actor"], row["round_number"], row["next_speaker"]
            )
        mark_signoffs_stale(conn, rt_id, now)
        maybe_compact_turns(conn, rt_id, min_batch_turns=4)
        conn.execute(
            "UPDATE roundtables SET next_speaker=?, round_number=?, updated_at=? WHERE id=?",
            (next_speaker, next_round, now, rt_id),
        )
        approved_row = conn.execute("SELECT * FROM roundtable_turns WHERE id=?", (turn_id,)).fetchone()
        approved_turn = _serialize_turn(approved_row)
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    result["turn"] = approved_turn
    result["approval_state"] = "published"
    active_actors = _event_actors(parts)
    _emit_event(
        "roundtable.turn",
        {
            "roundtable_id": rt_id,
            "turn_id": turn_id,
            "seq": approved_turn["seq"],
            "round_number": approved_turn["round_number"],
            "actor": approved_turn["actor"],
            "role": approved_turn["role"],
            "on_behalf_of": approved_turn["on_behalf_of"],
            "stance": approved_turn["stance"],
            "approved_by": actor,
            "next_speaker": next_speaker,
        },
        server=server,
        actors=active_actors,
        strict_actors=True,
    )
    _emit_event(
        "roundtable.turn_approved",
        {
            "roundtable_id": rt_id,
            "turn_id": turn_id,
            "actor": approved_turn["actor"],
            "approved_by": actor,
        },
        server=server,
        actors=active_actors,
        strict_actors=True,
    )
    return result


def reject_pending_turn(store, actor, rt_id, turn_id, *, server=None):
    """Principal owner, draft author, or active moderator rejects/discards an unpublished `pending_principal` turn."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
        turn_id = canonical_id(turn_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 或 turn_id 格式无效") from exc

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        turn = conn.execute(
            "SELECT * FROM roundtable_turns WHERE id=? AND roundtable_id=?",
            (turn_id, rt_id),
        ).fetchone()
        if turn is None:
            raise Fault(404, "找不到该圆桌发言")
        if _row_get(turn, "approval_state", "published") != "pending_principal":
            raise Fault(409, "仅待归属人放行的草稿可撤回拒绝")
        principal = _row_get(turn, "on_behalf_of", None)
        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        if actor not in {principal, turn["actor"]} and not can_fac:
            raise Fault(403, "仅该 BYOA 席位归属人类、草稿作者或主持人可撤回待审草稿")
        turn_actor = turn["actor"]
        has_reply = conn.execute(
            "SELECT 1 FROM roundtable_turns WHERE reply_to=? LIMIT 1",
            (turn_id,),
        ).fetchone()
        if has_reply is None:
            conn.execute("DELETE FROM roundtable_turns WHERE id=?", (turn_id,))
        else:
            conn.execute(
                "UPDATE roundtable_turns SET redacted=1, excluded_from_context=1 WHERE id=?",
                (turn_id,),
            )
        now = timestamp()
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    result["rejected_turn_id"] = turn_id
    result["approval_state"] = "pending_principal"
    result["on_behalf_of"] = principal
    result["turn_actor"] = turn_actor
    result["pending_actors"] = _event_actors(parts, only_actors=[principal, turn_actor, actor])
    _emit_event(
        "roundtable.turn_rejected",
        {
            "roundtable_id": rt_id,
            "turn_id": turn_id,
            "actor": turn_actor,
            "rejected_by": actor,
        },
        server=server,
        actors=_event_actors(parts, only_actors=[principal, turn_actor]),
        strict_actors=True,
    )
    return result


def redact_turn(store, actor, rt_id, turn_id, data=None, *, server=None):
    """Mark a published turn as redacted and/or excluded_from_context while preserving seq audit continuity."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
        turn_id = canonical_id(turn_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 或 turn_id 格式无效") from exc
    data = data or {}
    if data.keys() - {"redacted", "excluded_from_context"}:
        raise Fault(400, "发言脱敏请求包含未允许字段")
    redacted = _parse_bool_flag(data, "redacted", True)
    excluded = _parse_bool_flag(data, "excluded_from_context", True)

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        turn = conn.execute(
            "SELECT * FROM roundtable_turns WHERE id=? AND roundtable_id=?",
            (turn_id, rt_id),
        ).fetchone()
        if turn is None:
            raise Fault(404, "找不到该圆桌发言")
        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        if not can_fac and actor not in {turn["actor"], _row_get(turn, "on_behalf_of", None)}:
            raise Fault(403, "仅圆桌主持人、原发言者或席位归属人可脱敏/剔除该发言")
        conn.execute(
            "UPDATE roundtable_turns SET redacted=?, excluded_from_context=? WHERE id=?",
            (int(redacted), int(excluded), turn_id),
        )
        now = timestamp()
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    _emit_event(
        "roundtable.turn_redacted",
        {
            "roundtable_id": rt_id,
            "turn_id": turn_id,
            "redacted": redacted,
            "excluded_from_context": excluded,
            "by": actor,
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return result


def interject(store, actor, rt_id, data, *, server=None):
    """Active moderator or seated coordinator anytime interjection, arbitration, pause/resume, or steering."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    if data.keys() - {"text", "action", "next_speaker", "stance", "key"}:
        raise Fault(400, "主持人插话包含未允许字段")
    action = data.get("action", "steer")
    if action not in {"steer", "pause", "resume"}:
        raise Fault(400, "action 须为 steer、pause 或 resume")
    stance = data.get("stance", "moderation")
    if not isinstance(stance, str) or stance not in {"moderation", "arbitration"}:
        raise Fault(400, "插话 stance 须为 moderation 或 arbitration")
    text = _validate_large_text(data, "text", required=(action == "steer"))
    next_speaker = string(data, "next_speaker", required=False, limit=64) or None
    req_key = _req_key(data)

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_facilitate(store, actor, row, conn=conn, parts=parts):
            raise Fault(403, "仅圆桌在席主持人或受邀授权统筹官可执行插话调度")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}）")
        ai_seats = [
            p["actor"]
            for p in parts
            if p["role"] == "participant" and _row_get(p, "status", "active") == "active"
        ]
        if next_speaker and next_speaker not in ai_seats:
            raise Fault(400, "指定的 next_speaker 不是本圆桌活跃 AI 参与成员")
        new_status = row["status"]
        if action == "pause":
            new_status = "paused"
        elif action == "resume":
            new_status = "open"
        now = timestamp()
        if text:
            text_col, text_gzip, byte_size = encode_large_text(text)
            mentions, targets = _parse_mentions_and_targets(text, [], [], parts, self_actor=actor)
            existing = conn.execute(
                "SELECT 1 FROM roundtable_turns WHERE roundtable_id=? AND actor=? AND request_key=?",
                (rt_id, actor, req_key),
            ).fetchone()
            if existing is None:
                seq = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 FROM roundtable_turns WHERE roundtable_id=?",
                    (rt_id,),
                ).fetchone()[0]
                conn.execute(
                    """INSERT INTO roundtable_turns(
                        id, roundtable_id, seq, round_number, actor, role, stance, text, reply_to,
                        on_behalf_of, mentions_json, target_actors_json, approval_state,
                        approved_by, approved_at, redacted, excluded_from_context,
                        text_gzip, byte_size, request_key, created_at
                    ) VALUES (?,?,?,?,?,'moderator',?,?,NULL,NULL,?,?,'published',NULL,NULL,0,0,?,?,?,?)""",
                    (
                        uid(), rt_id, seq, row["round_number"], actor, stance, text_col,
                        as_json(mentions), as_json(targets), text_gzip, byte_size, req_key, now,
                    ),
                )
            if action == "steer":
                mark_signoffs_stale(conn, rt_id, now)
                maybe_compact_turns(conn, rt_id, min_batch_turns=4)
        final_next = next_speaker or row["next_speaker"]
        conn.execute(
            "UPDATE roundtables SET status=?, next_speaker=?, updated_at=? WHERE id=?",
            (new_status, final_next, now, rt_id),
        )
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    _emit_event(
        "roundtable.interjected",
        {
            "roundtable_id": rt_id,
            "action": action,
            "stance": stance,
            "status": new_status,
            "next_speaker": final_next,
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return result


def create_invite(store, actor, rt_id, data, *, server=None):
    """Create a 16-char HMAC-derived roundtable invite code for a human collaborator or BYOA agent."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    data = data or {}
    allowed = {
        "target_role", "principal_actor", "agent_mode", "speak_policy",
        "seat_role", "max_uses", "ttl_seconds", "key",
    }
    if data.keys() - allowed:
        raise Fault(400, "创建圆桌邀请码包含未允许字段")

    target_role = data.get("target_role", "human")
    if not isinstance(target_role, str) or target_role not in INVITE_TARGET_ROLES:
        raise Fault(400, f"target_role 须属于 {sorted(INVITE_TARGET_ROLES)}")

    default_mode = "byoa_mcp" if target_role == "participant" else "host_local"
    agent_mode = data.get("agent_mode", default_mode)
    if not isinstance(agent_mode, str) or agent_mode not in AGENT_MODES:
        raise Fault(400, f"agent_mode 须属于 {sorted(AGENT_MODES)}")

    speak_policy = data.get("speak_policy", "direct")
    if not isinstance(speak_policy, str) or speak_policy not in SPEAK_POLICIES:
        raise Fault(400, f"speak_policy 须属于 {sorted(SPEAK_POLICIES)}")

    if target_role == "human":
        seat_role = "human"
    else:
        seat_role = data.get("seat_role", "participant")
        if not isinstance(seat_role, str) or seat_role not in SEAT_ROLES:
            raise Fault(400, f"seat_role 须属于 {sorted(SEAT_ROLES)}")

    principal_actor = string(data, "principal_actor", required=False, limit=64) or None
    max_uses = data.get("max_uses", 1)
    if type(max_uses) is not int or not (1 <= max_uses <= 50):
        raise Fault(400, "max_uses 须为 1 至 50 的整数")
    ttl_seconds = data.get("ttl_seconds", DEFAULT_INVITE_TTL_SECONDS)
    if type(ttl_seconds) is not int or not (60 <= ttl_seconds <= MAX_INVITE_TTL_SECONDS):
        raise Fault(400, f"ttl_seconds 须为 60 至 {MAX_INVITE_TTL_SECONDS} 的整数秒")
    req_key = _req_key(data)
    state_dir = getattr(server, "state", None) or store.state_dir

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}），不能创建新邀请")
        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        actor_seat = _is_active_participant(parts, actor)
        if not can_fac:
            if not (
                target_role == "participant"
                and agent_mode == "byoa_mcp"
                and actor_seat is not None
                and actor_seat["role"] == "human"
                and (principal_actor is None or principal_actor == actor)
            ):
                raise Fault(403, "仅圆桌主持人可签发协作者邀请码（在席人类仅可签发归属本人的 BYOA 邀请）")
            principal_actor = actor

        if target_role == "participant" and principal_actor:
            p_seat = _is_active_participant(parts, principal_actor)
            if p_seat is None or p_seat["role"] not in ("moderator", "human"):
                raise Fault(400, f"principal_actor {principal_actor} 必须是本圆桌在席人类")
        if target_role == "human":
            principal_actor = None

        existing = conn.execute(
            "SELECT * FROM roundtable_invites WHERE roundtable_id=? AND created_by=? AND request_key=?",
            (rt_id, actor, req_key),
        ).fetchone()
        if existing is not None:
            raw_code = _derive_invite_code(state_dir, existing["id"])
            conn.execute("COMMIT")
            return {
                "id": existing["id"],
                "roundtable_id": rt_id,
                "code": _format_invite_code(raw_code),
                "target_role": existing["target_role"],
                "principal_actor": existing["principal_actor"],
                "agent_mode": existing["agent_mode"],
                "speak_policy": existing["speak_policy"],
                "seat_role": existing["seat_role"],
                "max_uses": existing["max_uses"],
                "used_count": existing["used_count"],
                "expires_at": existing["expires_at"],
                "created_by": existing["created_by"],
                "created_at": existing["created_at"],
            }

        invite_id = uid()
        raw_code = _derive_invite_code(state_dir, invite_id)
        code_hash = _invite_code_hash(raw_code)
        now_epoch = time.time()
        now = timestamp(now_epoch)
        expires_at = timestamp(now_epoch + ttl_seconds)
        conn.execute(
            """INSERT INTO roundtable_invites(
                id, roundtable_id, code_hash, target_role, principal_actor,
                agent_mode, speak_policy, seat_role, created_by,
                max_uses, used_count, expires_at, revoked_at, request_key, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,0,?,NULL,?,?)""",
            (
                invite_id, rt_id, code_hash, target_role, principal_actor,
                agent_mode, speak_policy, seat_role, actor,
                max_uses, expires_at, req_key, now,
            ),
        )
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        conn.execute("COMMIT")

    _emit_event(
        "roundtable.invite_created",
        {
            "roundtable_id": rt_id,
            "invite_id": invite_id,
            "target_role": target_role,
            "principal_actor": principal_actor,
            "created_by": actor,
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return {
        "id": invite_id,
        "roundtable_id": rt_id,
        "code": _format_invite_code(raw_code),
        "target_role": target_role,
        "principal_actor": principal_actor,
        "agent_mode": agent_mode,
        "speak_policy": speak_policy,
        "seat_role": seat_role,
        "max_uses": max_uses,
        "used_count": 0,
        "expires_at": expires_at,
        "created_by": actor,
        "created_at": now,
    }


def _seat_member_in_tx(
    conn,
    store,
    rt_id,
    row,
    parts,
    *,
    target,
    target_role,
    seat_role,
    principal_actor,
    agent_mode,
    speak_policy,
    can_command_ai,
    invited_by,
    now,
):
    """Seat or re-activate a member inside an active BEGIN IMMEDIATE transaction."""
    existing = next((p for p in parts if p["actor"] == target), None)
    actor_kind = "human" if target_role == "human" else "agent"
    if existing is not None:
        if _row_get(existing, "status", "active") == "active":
            raise Fault(409, f"成员 {target} 已在本圆桌在席名单中")
        conn.execute(
            """UPDATE roundtable_participants
               SET role=?, seat_role=?, actor_kind=?, status='active',
                   principal_actor=?, agent_mode=?, speak_policy=?, can_command_ai=?,
                   invited_by=?, revoked_at=NULL, revoked_by=NULL, added_at=?
               WHERE roundtable_id=? AND actor=?""",
            (
                target_role, seat_role, actor_kind,
                principal_actor, agent_mode, speak_policy, int(can_command_ai),
                invited_by, now, rt_id, target,
            ),
        )
    else:
        max_seat = conn.execute(
            "SELECT COALESCE(MAX(seat), 0) FROM roundtable_participants WHERE roundtable_id=?",
            (rt_id,),
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO roundtable_participants(
                roundtable_id, actor, seat, role, seat_role, actor_kind, status,
                principal_actor, agent_mode, speak_policy, can_command_ai,
                invited_by, revoked_at, revoked_by, added_at
            ) VALUES (?,?,?,?,?,?,'active',?,?,?,?,?,NULL,NULL,?)""",
            (
                rt_id, target, max_seat + 1, target_role, seat_role, actor_kind,
                principal_actor, agent_mode, speak_policy, int(can_command_ai),
                invited_by, now,
            ),
        )

    # Dynamic join during pending sign-off: insert/reset pending row for current conclusion_revision!
    cur_rev = int(_row_get(row, "conclusion_revision", 0))
    if target_role == "human" and cur_rev > 0 and _row_get(row, "draft_conclusion_json", None):
        conn.execute(
            """INSERT INTO roundtable_signoffs(
                roundtable_id, conclusion_revision, actor, decision,
                dissent_text, reserved_points_json, signature, signed_at
            ) VALUES (?,?,?,'pending','','[]',NULL,NULL)
            ON CONFLICT(roundtable_id, conclusion_revision, actor) DO UPDATE SET
                decision='pending', dissent_text='', reserved_points_json='[]',
                signature=NULL, signed_at=NULL""",
            (rt_id, cur_rev, target),
        )

    updates = ["updated_at=?"]
    params = [now]
    if target_role == "human" and _row_get(row, "visibility", "owner_only") == "owner_only":
        updates.append("visibility='multi_human'")
    if target_role == "participant" and not row["next_speaker"]:
        updates.append("next_speaker=?")
        params.append(target)
    params.append(rt_id)
    conn.execute(f"UPDATE roundtables SET {', '.join(updates)} WHERE id=?", params)


def redeem_invite(store, actor, data, *, server=None):
    """Redeem a 16-char invite code to join a roundtable (works for `scopes: []` collaborators & BYOA agents)."""
    setup(store)
    store.check_access(actor)
    data = data or {}
    if data.keys() - {"code", "key"}:
        raise Fault(400, "兑换邀请码包含未允许字段")
    raw = string(data, "code", required=True, limit=32).replace("-", "").strip().upper()
    if len(raw) != 16 or any(ch not in CODE_ALPHABET for ch in raw):
        raise Fault(400, "邀请码格式无效")
    code_hash = _invite_code_hash(raw)
    ident = store._identity(actor)

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        store.require_grant(conn, actor, ident)
        inv = conn.execute(
            "SELECT * FROM roundtable_invites WHERE code_hash=?",
            (code_hash,),
        ).fetchone()
        if inv is None:
            raise Fault(404, "邀请码不存在或已失效")
        now = timestamp()
        if inv["revoked_at"] is not None:
            raise Fault(409, "该邀请码已被撤销")
        if inv["expires_at"] <= now:
            raise Fault(409, "该邀请码已过期")
        if int(inv["used_count"]) >= int(inv["max_uses"]):
            raise Fault(409, "该邀请码已达到最大使用次数")

        rt_id = inv["roundtable_id"]
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"目标圆桌已结束（{row['status']}），不能再加入")

        target_role = inv["target_role"]
        if target_role == "human" and ident.get("role") != "user":
            raise Fault(403, "该邀请码仅限人类协作者账号兑换")
        if target_role == "participant" and ident.get("role") != "agent":
            raise Fault(403, "该邀请码仅限 Agent 身份兑换")

        principal_actor = inv["principal_actor"] or ident.get("principal_actor")
        if inv["principal_actor"] and ident.get("principal_actor") and inv["principal_actor"] != ident["principal_actor"]:
            raise Fault(403, "该邀请码绑定的归属人类与当前 Agent 身份不匹配")
        if target_role == "participant" and principal_actor:
            if _is_active_participant(parts, principal_actor) is None:
                raise Fault(409, "该 BYOA 邀请码绑定的归属人类已不在席")

        active_humans = [p for p in parts if p["role"] in ("moderator", "human") and _row_get(p, "status", "active") == "active"]
        active_ai = [p for p in parts if p["role"] == "participant" and _row_get(p, "status", "active") == "active"]
        if target_role == "human" and len(active_humans) >= MAX_HUMANS:
            raise Fault(409, f"本圆桌人类席位已达上限（{MAX_HUMANS}）")
        if target_role == "participant" and len(active_ai) >= MAX_AI_PARTICIPANTS:
            raise Fault(409, f"本圆桌 AI 席位已达上限（{MAX_AI_PARTICIPANTS}）")

        _seat_member_in_tx(
            conn, store, rt_id, row, parts,
            target=actor,
            target_role=target_role,
            seat_role=inv["seat_role"],
            principal_actor=principal_actor if target_role == "participant" else None,
            agent_mode=inv["agent_mode"],
            speak_policy=inv["speak_policy"],
            can_command_ai=False,
            invited_by=inv["created_by"],
            now=now,
        )
        conn.execute(
            "UPDATE roundtable_invites SET used_count = used_count + 1 WHERE id=?",
            (inv["id"],),
        )
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    rt_dict = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    _emit_event(
        "roundtable.participant_joined",
        {
            "roundtable_id": rt_id,
            "actor": actor,
            "role": target_role,
            "principal_actor": principal_actor if target_role == "participant" else None,
            "via": "invite_code",
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return {
        "invite_id": inv["id"],
        "roundtable_id": rt_id,
        "actor": actor,
        "role": target_role,
        "roundtable": rt_dict,
    }


def invite_participant(store, actor, rt_id, data, *, server=None):
    """Directly seat an existing human collaborator, host AI, or partner BYOA agent into a roundtable."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    data = data or {}
    allowed = {"actor", "role", "seat_role", "principal_actor", "agent_mode", "speak_policy", "can_command_ai"}
    if data.keys() - allowed:
        raise Fault(400, "邀请圆桌成员包含未允许字段")
    target = string(data, "actor", required=True, limit=64)
    target_ident = store.identities.get(target)
    if not target_ident or is_archived(target_ident):
        raise Fault(404, f"找不到可邀请的成员身份：{target}")

    raw_role = data.get("role")
    if raw_role is None or raw_role == "":
        target_role = "human" if target_ident.get("role") == "user" else "participant"
    elif isinstance(raw_role, str) and raw_role in INVITE_TARGET_ROLES:
        target_role = raw_role
    else:
        raise Fault(400, f"role 须属于 {sorted(INVITE_TARGET_ROLES)}")

    if target_role == "human" and target_ident.get("role") != "user":
        raise Fault(400, f"成员 {target} 不是人类身份，不能以 human 角色入席")
    if target_role == "participant" and target_ident.get("role") != "agent":
        raise Fault(400, f"成员 {target} 不是 Agent 身份，不能以 participant 角色入席")

    if target_role == "human":
        seat_role = "human"
    else:
        seat_role = data.get("seat_role", "participant") or "participant"
        if not isinstance(seat_role, str) or seat_role not in SEAT_ROLES:
            raise Fault(400, f"seat_role 须属于 {sorted(SEAT_ROLES)}")

    principal_actor = string(data, "principal_actor", required=False, limit=64) or target_ident.get("principal_actor") or None
    is_byoa = _is_byoa_identity(target_ident)
    raw_mode = data.get("agent_mode")
    if raw_mode is None or raw_mode == "":
        agent_mode = "byoa_mcp" if (target_role == "participant" and (is_byoa or principal_actor)) else "host_local"
    elif isinstance(raw_mode, str) and raw_mode in AGENT_MODES:
        agent_mode = raw_mode
    else:
        raise Fault(400, f"agent_mode 须属于 {sorted(AGENT_MODES)}")

    speak_policy = data.get("speak_policy", "direct")
    if not isinstance(speak_policy, str) or speak_policy not in SPEAK_POLICIES:
        raise Fault(400, f"speak_policy 须属于 {sorted(SPEAK_POLICIES)}")
    can_command_ai = _parse_bool_flag(data, "can_command_ai", False) if target_role == "human" else False

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}），不能邀请新成员")

        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        actor_seat = _is_active_participant(parts, actor)
        if not can_fac:
            # Active human may attach their own pre-registered BYOA agent (`principal_actor == actor`).
            if not (
                target_role == "participant"
                and agent_mode == "byoa_mcp"
                and actor_seat is not None
                and actor_seat["role"] == "human"
                and target_ident.get("principal_actor") == actor
                and (principal_actor is None or principal_actor == actor)
            ):
                raise Fault(403, "仅圆桌主持人可邀请新成员（在席人类仅可带入归属本人的 BYOA Agent）")
            principal_actor = actor

        store.require_grant(conn, target, target_ident)
        if target_role == "participant" and not is_byoa and row["scope"] not in target_ident.get("scopes", []):
            raise Fault(403, f"宿主 Agent {target} 不在范围 {row['scope']} 的授权内")
        if target_role == "participant" and principal_actor:
            p_seat = _is_active_participant(parts, principal_actor)
            if p_seat is None or p_seat["role"] not in ("moderator", "human"):
                raise Fault(400, f"BYOA 席位归属人类 {principal_actor} 须为本圆桌在席人类")

        active_humans = [p for p in parts if p["role"] in ("moderator", "human") and _row_get(p, "status", "active") == "active"]
        active_ai = [p for p in parts if p["role"] == "participant" and _row_get(p, "status", "active") == "active"]
        if target_role == "human" and len(active_humans) >= MAX_HUMANS:
            raise Fault(409, f"本圆桌人类席位已达上限（{MAX_HUMANS}）")
        if target_role == "participant" and len(active_ai) >= MAX_AI_PARTICIPANTS:
            raise Fault(409, f"本圆桌 AI 席位已达上限（{MAX_AI_PARTICIPANTS}）")

        now = timestamp()
        _seat_member_in_tx(
            conn, store, rt_id, row, parts,
            target=target,
            target_role=target_role,
            seat_role=seat_role,
            principal_actor=principal_actor if target_role == "participant" else None,
            agent_mode=agent_mode,
            speak_policy=speak_policy,
            can_command_ai=can_command_ai,
            invited_by=actor,
            now=now,
        )
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    _emit_event(
        "roundtable.participant_joined",
        {
            "roundtable_id": rt_id,
            "actor": target,
            "role": target_role,
            "principal_actor": principal_actor if target_role == "participant" else None,
            "invited_by": actor,
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return result


def update_participant_policy(store, actor, rt_id, target, data, *, server=None):
    """Update per-seat policy (`speak_policy` direct/human_gated, `can_command_ai`, `seat_role`)."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    data = data or {}
    allowed = {"speak_policy", "can_command_ai", "seat_role"}
    if not data or data.keys() - allowed:
        raise Fault(400, "席位策略更新仅允许 speak_policy、can_command_ai、seat_role")

    new_speak = None
    if "speak_policy" in data:
        val = data["speak_policy"]
        if not isinstance(val, str) or val not in SPEAK_POLICIES:
            raise Fault(400, f"speak_policy 须属于 {sorted(SPEAK_POLICIES)}")
        new_speak = val
    new_cmd = None
    if "can_command_ai" in data:
        new_cmd = _parse_bool_flag(data, "can_command_ai", False)
    new_seat_role = None
    if "seat_role" in data:
        val = data["seat_role"]
        if not isinstance(val, str) or val not in SEAT_ROLES:
            raise Fault(400, f"seat_role 须属于 {sorted(SEAT_ROLES)}")
        new_seat_role = val

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        target_seat = _is_active_participant(parts, target)
        if target_seat is None:
            raise Fault(404, f"找不到在席成员：{target}")

        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        is_principal = (
            target_seat["role"] == "participant"
            and _row_get(target_seat, "principal_actor", None) == actor
        )
        if not can_fac:
            if not (is_principal and new_cmd is None and new_seat_role is None and new_speak is not None):
                raise Fault(403, "仅圆桌主持人可调整席位权限（归属人类仅可切换本人 BYOA 席位的 speak_policy）")

        sets = []
        params = []
        if new_speak is not None:
            if target_seat["role"] != "participant":
                raise Fault(400, "仅 AI 席位支持配置 speak_policy")
            sets.append("speak_policy=?")
            params.append(new_speak)
        if new_cmd is not None:
            if target_seat["role"] not in ("moderator", "human"):
                raise Fault(400, "仅人类席位支持配置 can_command_ai")
            sets.append("can_command_ai=?")
            params.append(int(new_cmd))
        if new_seat_role is not None:
            if target_seat["role"] != "participant":
                raise Fault(400, "仅 AI 席位支持修改 seat_role")
            sets.append("seat_role=?")
            params.append(new_seat_role)
        params.extend([rt_id, target])
        conn.execute(
            f"UPDATE roundtable_participants SET {', '.join(sets)} WHERE roundtable_id=? AND actor=?",
            params,
        )
        now = timestamp()
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    _emit_event(
        "roundtable.participant_updated",
        {
            "roundtable_id": rt_id,
            "actor": target,
            "speak_policy": new_speak,
            "can_command_ai": new_cmd,
            "seat_role": new_seat_role,
            "updated_by": actor,
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return result


def _revoke_seat_atomic(store, actor, rt_id, target, data=None, *, server=None, self_leave=False):
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    data = data or {}
    allowed = {"exclude_future_context", "exclude_from_context", "redact_turns", "withdraw_cards", "reason"}
    if data.keys() - allowed:
        raise Fault(400, "移除/退席请求包含未允许字段")
    exclude_ctx = _parse_bool_flag(data, "exclude_future_context", False) or _parse_bool_flag(
        data, "exclude_from_context", False
    )
    redact_turns = _parse_bool_flag(data, "redact_turns", False)
    withdraw_cards = _parse_bool_flag(data, "withdraw_cards", False) or exclude_ctx

    remaining_counts = {}
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        target_seat = _is_active_participant(parts, target)
        if target_seat is None:
            raise Fault(404, f"找不到活跃席位：{target}")
        if target_seat["role"] == "moderator":
            raise Fault(409, "圆桌主持人不能退席或被移除，请直接收敛或关闭圆桌")

        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        is_principal = (
            target_seat["role"] == "participant"
            and _row_get(target_seat, "principal_actor", None) == actor
        )
        if not (actor == target or can_fac or is_principal):
            raise Fault(403, "仅圆桌主持人、席位归属人或本人可移除/退出该席位")

        now = timestamp()
        conn.execute(
            """UPDATE roundtable_participants
               SET status='removed', revoked_at=?, revoked_by=?
               WHERE roundtable_id=? AND actor=? AND status='active'""",
            (now, actor, rt_id, target),
        )
        revoked_actors = [target]

        # Atomic cascading revocation: revoking a human revokes ALL active BYOA seats bound to them!
        target_is_human = (
            target_seat["role"] == "human"
            or _row_get(target_seat, "actor_kind", "agent") == "human"
        )
        if target_is_human:
            child_rows = conn.execute(
                """SELECT actor FROM roundtable_participants
                   WHERE roundtable_id=? AND principal_actor=? AND status='active'""",
                (rt_id, target),
            ).fetchall()
            child_actors = [r["actor"] for r in child_rows]
            if child_actors:
                conn.execute(
                    """UPDATE roundtable_participants
                       SET status='removed', revoked_at=?, revoked_by=?
                       WHERE roundtable_id=? AND principal_actor=? AND status='active'""",
                    (now, actor, rt_id, target),
                )
                revoked_actors.extend(child_actors)
            conn.execute(
                """UPDATE roundtable_invites
                   SET revoked_at=?
                   WHERE roundtable_id=? AND (created_by=? OR principal_actor=?) AND revoked_at IS NULL""",
                (now, rt_id, target, target),
            )

        placeholders = ",".join("?" for _ in revoked_actors)
        # Purge any unpublished pending_principal drafts authored by revoked actors.
        conn.execute(
            f"""DELETE FROM roundtable_turns
                WHERE roundtable_id=? AND actor IN ({placeholders})
                  AND approval_state='pending_principal'
                  AND id NOT IN (
                      SELECT reply_to FROM roundtable_turns
                      WHERE roundtable_id=? AND reply_to IS NOT NULL
                  )""",
            [rt_id, *revoked_actors, rt_id],
        )
        conn.execute(
            f"""UPDATE roundtable_turns
                SET redacted=1, excluded_from_context=1
                WHERE roundtable_id=? AND actor IN ({placeholders})
                  AND approval_state='pending_principal'""",
            [rt_id, *revoked_actors],
        )

        if redact_turns:
            conn.execute(
                f"""UPDATE roundtable_turns
                    SET redacted=1, excluded_from_context=1
                    WHERE roundtable_id=? AND actor IN ({placeholders})""",
                [rt_id, *revoked_actors],
            )
        elif exclude_ctx:
            conn.execute(
                f"""UPDATE roundtable_turns
                    SET excluded_from_context=1
                    WHERE roundtable_id=? AND actor IN ({placeholders})""",
                [rt_id, *revoked_actors],
            )

        if withdraw_cards:
            conn.execute(
                f"""UPDATE roundtable_context_cards
                    SET withdrawn_at=?, withdrawn_by=?, pinned=0,
                        content_text='', content_gzip=NULL, updated_at=?
                    WHERE roundtable_id=? AND owner_actor IN ({placeholders}) AND withdrawn_at IS NULL""",
                [now, actor, now, rt_id, *revoked_actors],
            )

        remaining_ai = [
            r["actor"]
            for r in conn.execute(
                """SELECT actor FROM roundtable_participants
                   WHERE roundtable_id=? AND role='participant' AND status='active'
                   ORDER BY CASE WHEN agent_mode='host_local' THEN 0 ELSE 1 END, seat ASC""",
                (rt_id,),
            ).fetchall()
        ]
        next_speaker = row["next_speaker"]
        if next_speaker in revoked_actors or (next_speaker and next_speaker not in remaining_ai):
            next_speaker = remaining_ai[0] if remaining_ai else None

        conn.execute(
            "UPDATE roundtables SET next_speaker=?, updated_at=? WHERE id=?",
            (next_speaker, now, rt_id),
        )

        for rev_actor in revoked_actors:
            remaining_counts[rev_actor] = conn.execute(
                "SELECT count(*) FROM roundtable_participants WHERE actor=? AND status='active'",
                (rev_actor,),
            ).fetchone()[0]

        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    # Immediately invalidate browser sessions for revoked collaborators with no remaining active access!
    if server is not None and hasattr(server, "invalidate_actor_sessions"):
        for rev_actor in revoked_actors:
            if rev_actor == store.owner_id:
                continue
            ident = store.identities.get(rev_actor) or {}
            has_project_scopes = bool(ident.get("scopes"))
            is_collab = ident.get("member_kind") == "collaborator" or not has_project_scopes
            if is_collab and remaining_counts.get(rev_actor, 0) == 0:
                try:
                    server.invalidate_actor_sessions(rev_actor)
                except Exception:
                    pass

    _emit_event(
        "roundtable.participant_removed",
        {
            "roundtable_id": rt_id,
            "removed": target,
            "cascaded_revoked": revoked_actors[1:],
            "by": actor,
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )

    if self_leave or actor in revoked_actors:
        return {
            "roundtable_id": rt_id,
            "left": target,
            "removed": target,
            "cascaded_revoked": revoked_actors[1:],
            "revoked_actors": revoked_actors,
            "status": "removed",
        }
    rt_dict = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    return {
        "roundtable_id": rt_id,
        "removed": target,
        "cascaded_revoked": revoked_actors[1:],
        "revoked_actors": revoked_actors,
        "roundtable": rt_dict,
    }


def remove_participant(store, actor, rt_id, target, data=None, *, server=None):
    """Remove an active participant and atomically cascade-revoke all BYOA seats owned by a removed human."""
    return _revoke_seat_atomic(store, actor, rt_id, target, data, server=server, self_leave=False)


def leave_roundtable(store, actor, rt_id, data=None, *, server=None):
    """Self-leave a roundtable, atomically cascade-revoking all own BYOA seats and invalidating session if empty."""
    return _revoke_seat_atomic(store, actor, rt_id, actor, data, server=server, self_leave=True)


def list_context_cards(store, actor, rt_id):
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    with closing(store._connect()) as conn:
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "默认零共享：仅本圆桌在席成员可查看上下文卡片")
        cards, _, _ = _load_extended(conn, rt_id)
        return {
            "roundtable_id": rt_id,
            "cards": [_serialize_card_index(c) for c in cards],
        }


def add_context_card(store, actor, rt_id, data, *, server=None):
    """Add an uncapped (up to 2 MiB, lossless zlib) multi-source context card with PRIVATE_MATERIAL enforcement."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    data = data or {}
    allowed = {
        "title", "content", "summary", "source_node", "project_alias",
        "branch_ref", "commit_head", "pinned", "key",
    }
    if data.keys() - allowed:
        raise Fault(400, "上下文卡片包含未允许字段")
    title = _clean(string(data, "title", required=True, limit=200), "card.title")
    content = _validate_large_text(data, "content", required=True, preserve_whitespace=True)
    source_node = _clean(string(data, "source_node", required=False, limit=120), "card.source_node")
    project_alias = _clean(string(data, "project_alias", required=False, limit=80), "card.project_alias")
    if project_alias and not PROJECT_ALIAS_RE.fullmatch(project_alias):
        raise Fault(400, "card.project_alias 格式无效")
    branch_ref = _clean(string(data, "branch_ref", required=False, limit=120), "card.branch_ref")
    if branch_ref and (".." in branch_ref or not BRANCH_RE.fullmatch(branch_ref)):
        raise Fault(400, "card.branch_ref 分支名格式无效")
    commit_head = _clean(string(data, "commit_head", required=False, limit=80), "card.commit_head")
    if commit_head and not COMMIT_HEAD_RE.fullmatch(commit_head):
        raise Fault(400, "card.commit_head 格式无效")
    raw_summary = _clean(string(data, "summary", required=False, limit=600), "card.summary")
    summary = raw_summary or extract_card_summary(title, content, max_chars=480)
    pinned = _parse_bool_flag(data, "pinned", False)
    req_key = _req_key(data)
    content_text, content_gzip, byte_size = encode_large_text(content)

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "默认零共享：仅本圆桌在席成员可提交上下文卡片")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}），不能追加上下文卡片")

        existing = conn.execute(
            """SELECT id, roundtable_id, owner_actor, source_node, project_alias, branch_ref, commit_head,
                      title, summary, byte_size, (content_gzip IS NOT NULL) AS is_compressed,
                      pinned, withdrawn_at, withdrawn_by, created_at, updated_at
               FROM roundtable_context_cards
               WHERE roundtable_id=? AND owner_actor=? AND request_key=?""",
            (rt_id, actor, req_key),
        ).fetchone()
        if existing is not None:
            card_idx = _serialize_card_index(existing)
            conn.execute("COMMIT")
            return {**card_idx, "card": card_idx}

        active_count = conn.execute(
            "SELECT count(*) FROM roundtable_context_cards WHERE roundtable_id=? AND withdrawn_at IS NULL",
            (rt_id,),
        ).fetchone()[0]
        if active_count >= MAX_CONTEXT_CARDS:
            raise Fault(409, f"本圆桌活跃上下文卡片已达上限（{MAX_CONTEXT_CARDS}）")

        card_id = uid()
        now = timestamp()
        conn.execute(
            """INSERT INTO roundtable_context_cards(
                id, roundtable_id, owner_actor, source_node, project_alias, branch_ref, commit_head,
                title, summary, content_text, content_gzip, byte_size, pinned,
                withdrawn_at, withdrawn_by, request_key, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,?,?)""",
            (
                card_id, rt_id, actor, source_node, project_alias, branch_ref, commit_head,
                title, summary, content_text, content_gzip, byte_size, int(pinned),
                req_key, now, now,
            ),
        )
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        saved = conn.execute(
            """SELECT id, roundtable_id, owner_actor, source_node, project_alias, branch_ref, commit_head,
                      title, summary, byte_size, (content_gzip IS NOT NULL) AS is_compressed,
                      pinned, withdrawn_at, withdrawn_by, created_at, updated_at
               FROM roundtable_context_cards WHERE id=?""",
            (card_id,),
        ).fetchone()
        card_idx = _serialize_card_index(saved)
        conn.execute("COMMIT")

    _emit_event(
        "roundtable.card_added",
        {
            "roundtable_id": rt_id,
            "card_id": card_id,
            "owner_actor": actor,
            "title": title,
            "byte_size": byte_size,
            "pinned": pinned,
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return {**card_idx, "card": card_idx}


def get_context_card(store, actor, rt_id, card_id):
    """Retrieve a single context card with lossless full UTF-8 content (or tombstone if withdrawn)."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
        card_id = canonical_id(card_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 或 card_id 格式无效") from exc
    with closing(store._connect()) as conn:
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "默认零共享：仅本圆桌在席成员可读取上下文卡片")
        card = conn.execute(
            "SELECT * FROM roundtable_context_cards WHERE id=? AND roundtable_id=?",
            (card_id, rt_id),
        ).fetchone()
        if card is None:
            raise Fault(404, "找不到该上下文卡片")
        card_idx = _serialize_card_index(card)
        if card_idx["withdrawn"]:
            card_idx["content"] = ""
        else:
            card_idx["content"] = decode_large_text(card["content_text"], card["content_gzip"])
        return card_idx


def withdraw_context_card(store, actor, rt_id, card_id, *, server=None):
    """Withdraw a context card, purging its stored content and leaving an audit tombstone."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
        card_id = canonical_id(card_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 或 card_id 格式无效") from exc
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        card = conn.execute(
            "SELECT * FROM roundtable_context_cards WHERE id=? AND roundtable_id=?",
            (card_id, rt_id),
        ).fetchone()
        if card is None:
            raise Fault(404, "找不到该上下文卡片")
        owner_seat = next((p for p in parts if p["actor"] == card["owner_actor"]), None)
        owner_principal = _row_get(owner_seat, "principal_actor", None) if owner_seat is not None else None
        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        if not can_fac and actor not in {card["owner_actor"], owner_principal}:
            raise Fault(403, "仅卡片提交者、其归属人类或圆桌主持人可撤回该卡片")
        now = timestamp()
        conn.execute(
            """UPDATE roundtable_context_cards
               SET withdrawn_at=?, withdrawn_by=?, pinned=0,
                   content_text='', content_gzip=NULL, updated_at=?
               WHERE id=?""",
            (now, actor, now, card_id),
        )
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    _emit_event(
        "roundtable.card_withdrawn",
        {"roundtable_id": rt_id, "card_id": card_id, "withdrawn_by": actor},
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return {
        "id": card_id,
        "roundtable_id": rt_id,
        "withdrawn": True,
        "withdrawn_at": now,
        "withdrawn_by": actor,
        "roundtable": _serialize(
            row, parts, turns, links, vers,
            cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
        ),
    }


def pin_context_card(store, actor, rt_id, card_id, data=None, *, server=None):
    """Pin or unpin an active context card into Layer 2 prompt context."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
        card_id = canonical_id(card_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 或 card_id 格式无效") from exc
    data = data or {}
    if data.keys() - {"pinned"}:
        raise Fault(400, "置顶卡片请求包含未允许字段")
    pinned = _parse_bool_flag(data, "pinned", True)

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        card = conn.execute(
            "SELECT * FROM roundtable_context_cards WHERE id=? AND roundtable_id=?",
            (card_id, rt_id),
        ).fetchone()
        if card is None:
            raise Fault(404, "找不到该上下文卡片")
        if card["withdrawn_at"] is not None:
            raise Fault(409, "已撤回的卡片不能置顶")
        seat = _is_active_participant(parts, actor)
        can_fac = _can_facilitate(store, actor, row, conn=conn, parts=parts)
        if not can_fac and seat["role"] not in ("moderator", "human") and actor != card["owner_actor"]:
            raise Fault(403, "仅圆桌在席人类、主持人或卡片提交者可置顶卡片")
        now = timestamp()
        conn.execute(
            "UPDATE roundtable_context_cards SET pinned=?, updated_at=? WHERE id=?",
            (int(pinned), now, card_id),
        )
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    _emit_event(
        "roundtable.card_updated",
        {"roundtable_id": rt_id, "card_id": card_id, "pinned": pinned, "by": actor},
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return {
        "id": card_id,
        "roundtable_id": rt_id,
        "pinned": pinned,
        "roundtable": _serialize(
            row, parts, turns, links, vers,
            cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
        ),
    }


def compact_roundtable(store, actor, rt_id, data=None, *, server=None):
    """Explicitly trigger rolling structured compaction on older published turns."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    data = data or {}
    if data.keys() - {"raw_window_turns", "raw_budget_bytes", "force"}:
        raise Fault(400, "手动触发压缩包含未允许字段")
    raw_window_turns = data.get("raw_window_turns", 16)
    if type(raw_window_turns) is not int or not (0 <= raw_window_turns <= 200):
        raise Fault(400, "raw_window_turns 须为 0 至 200 的整数")
    raw_budget_bytes = data.get("raw_budget_bytes", 24576)
    if type(raw_budget_bytes) is not int or not (1024 <= raw_budget_bytes <= 262144):
        raise Fault(400, "raw_budget_bytes 须为 1024 至 262144 的整数")
    force = _parse_bool_flag(data, "force", True)

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        seat = _is_active_participant(parts, actor)
        if not _can_facilitate(store, actor, row, conn=conn, parts=parts) and seat["role"] not in ("moderator", "human"):
            raise Fault(403, "仅在席人类或主持人可手动触发历史讨论压缩")
        comp = maybe_compact_turns(
            conn,
            rt_id,
            raw_window_turns=raw_window_turns,
            raw_budget_bytes=raw_budget_bytes,
            force=force,
        )
        if comp is not None:
            conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (timestamp(), rt_id))
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    if comp is not None:
        _emit_event(
            "roundtable.compacted",
            {
                "roundtable_id": rt_id,
                "compaction_id": comp["id"],
                "seq_from": comp["seq_from"],
                "seq_to": comp["seq_to"],
                "source_bytes": comp["source_bytes"],
                "compacted_bytes": comp["compacted_bytes"],
            },
            server=server,
            actors=_event_actors(parts),
            strict_actors=True,
        )
    return {
        "roundtable_id": rt_id,
        "compacted": comp is not None,
        "compaction": comp,
        "roundtable": _serialize(
            row, parts, turns, links, vers,
            cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
        ),
    }


def conclude_roundtable(store, actor, rt_id, data, *, server=None):
    """Propose a conclusion draft (multi-human) or fast-path converge (single active human V1 compat)."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    if data.keys() - {"decision", "consensus", "dissents", "close"}:
        raise Fault(400, "收敛签收包含未允许字段")
    decision = _clean(string(data, "decision", required=True, limit=2500), "decision")
    consensus = data.get("consensus", [])
    if not isinstance(consensus, list) or len(consensus) > 20 or not all(
            isinstance(x, str) and x.strip() and len(x) <= 500 for x in consensus):
        raise Fault(400, "consensus 须为最多 20 条非空字符串列表")
    consensus = [_clean(x.strip(), "consensus") for x in consensus]
    dissents = data.get("dissents", [])
    if not isinstance(dissents, list) or len(dissents) > 20:
        raise Fault(400, "dissents 须为最多 20 条分歧保留列表")
    cleaned_dissents = []
    for idx, d in enumerate(dissents):
        if not isinstance(d, dict) or d.keys() - {"actor", "point"}:
            raise Fault(400, f"dissents[{idx}] 须包含 actor 与 point")
        who = _clean(string(d, "actor", required=True, limit=64), f"dissents[{idx}].actor")
        point = _clean(string(d, "point", required=True, limit=600), f"dissents[{idx}].point")
        cleaned_dissents.append({"actor": who, "point": point})
    want_close = bool(data.get("close"))
    final_status = "closed" if want_close else "converged"

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "默认零共享：仅本圆桌在席人类主持人可发起签收")
        actor_ident = store._identity(actor)
        actor_seat = _is_active_participant(parts, actor)
        if actor_ident.get("role") != "user" or actor_seat is None or actor_seat["role"] not in ("moderator", "human"):
            raise Fault(403, "仅在席人类成员可签收圆桌结论")
        can_propose = (
            actor_seat["role"] == "moderator"
            or (actor == store.owner_id and store._is_coordinator(row["moderator"]))
        )
        if not can_propose:
            raise Fault(403, "仅圆桌主持人可发布结论草案或定稿，协作者请使用 /signoff 表态")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}）")

        active_humans = _active_human_actors(parts, store=store)
        now = timestamp()
        prev_rev = int(_row_get(row, "conclusion_revision", 0))
        new_rev = prev_rev + 1

        # Supersede any previous draft revision's signed/reserved rows as stale (full audit trail kept!).
        if prev_rev > 0:
            conn.execute(
                """UPDATE roundtable_signoffs
                   SET decision='stale'
                   WHERE roundtable_id=? AND conclusion_revision=? AND decision IN ('signed', 'reserved')""",
                (rt_id, prev_rev),
            )

        if len(active_humans) <= 1:
            # V1 single-human fast-path: converge/close in one step (100% backward compatible).
            conclusion = {
                "revision": new_rev,
                "decision": decision,
                "consensus": consensus,
                "dissents": cleaned_dissents,
                "signed_by": actor,
                "signed_at": now,
            }
            conn.execute(
                """INSERT INTO roundtable_signoffs(
                    roundtable_id, conclusion_revision, actor, decision,
                    dissent_text, reserved_points_json, signature, signed_at
                ) VALUES (?,?,?,'signed','','[]',NULL,?)""",
                (rt_id, new_rev, actor, now),
            )
            conn.execute(
                """UPDATE roundtables
                   SET status=?, conclusion_json=?, draft_conclusion_json=NULL,
                       conclusion_revision=?, next_speaker=NULL, concluded_at=?, updated_at=?
                   WHERE id=?""",
                (final_status, as_json(conclusion), new_rev, now, now, rt_id),
            )
            event_name = "roundtable.concluded"
            event_payload = {
                "roundtable_id": rt_id,
                "status": final_status,
                "signed_by": actor,
                "revision": new_rev,
                "dissent_count": len(cleaned_dissents),
            }
        else:
            # Multi-human sign-off path: keep status='open', store draft_conclusion_json & initialize per-human rows.
            draft = {
                "revision": new_rev,
                "decision": decision,
                "consensus": consensus,
                "dissents": cleaned_dissents,
                "proposed_by": actor,
                "proposed_at": now,
                "close": want_close,
            }
            conn.execute(
                """UPDATE roundtables
                   SET status='open', draft_conclusion_json=?, conclusion_revision=?, updated_at=?
                   WHERE id=?""",
                (as_json(draft), new_rev, now, rt_id),
            )
            for h in active_humans:
                dec = "signed" if h == actor else "pending"
                signed_at = now if h == actor else None
                conn.execute(
                    """INSERT INTO roundtable_signoffs(
                        roundtable_id, conclusion_revision, actor, decision,
                        dissent_text, reserved_points_json, signature, signed_at
                    ) VALUES (?,?,?,?, '', '[]', NULL, ?)""",
                    (rt_id, new_rev, h, dec, signed_at),
                )
            event_name = "roundtable.draft_proposed"
            event_payload = {
                "roundtable_id": rt_id,
                "status": "open",
                "proposed_by": actor,
                "revision": new_rev,
                "active_humans": active_humans,
                "dissent_count": len(cleaned_dissents),
            }

        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    _emit_event(
        event_name,
        event_payload,
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return result


def sign_roundtable(store, actor, rt_id, data, *, server=None):
    """Submit an individual active human's three-state sign-off (`signed`, `reserved`, `objected`)."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    data = data or {}
    allowed = {"decision", "dissent_text", "reserved_points", "revision", "signature", "auto_finalize"}
    if data.keys() - allowed:
        raise Fault(400, "签收表态包含未允许字段")
    decision = data.get("decision")
    if not isinstance(decision, str) or decision not in SUBMITTABLE_SIGNOFF_DECISIONS:
        raise Fault(400, f"decision 须属于 {sorted(SUBMITTABLE_SIGNOFF_DECISIONS)}")
    dissent_text = string(data, "dissent_text", required=False, limit=1500)
    if dissent_text:
        _clean(dissent_text, "dissent_text")
    raw_rp = data.get("reserved_points", [])
    if not isinstance(raw_rp, list) or len(raw_rp) > 10 or not all(
        isinstance(x, str) and x.strip() and len(x.strip()) <= 400 for x in raw_rp
    ):
        raise Fault(400, "reserved_points 须为最多 10 条非空字符串列表")
    reserved_points = [_clean(x.strip(), "reserved_points") for x in raw_rp]

    if decision == "reserved" and not dissent_text and not reserved_points:
        raise Fault(400, "选择保留异议（reserved）时须填写 dissent_text 或 reserved_points")
    if decision == "objected" and not dissent_text:
        raise Fault(400, "选择反对（objected）时须填写反对理由 dissent_text")

    signature = string(data, "signature", required=False, limit=512) or None
    if signature:
        _clean(signature, "signature")
    expected_rev = data.get("revision")
    if expected_rev is not None and type(expected_rev) is not int:
        raise Fault(400, "revision 须为整数")
    auto_finalize = _parse_bool_flag(data, "auto_finalize", False)

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "默认零共享：仅本圆桌在席人类成员可签收")
        actor_ident = store._identity(actor)
        actor_seat = _is_active_participant(parts, actor)
        if actor_ident.get("role") != "user" or actor_seat is None or actor_seat["role"] not in ("moderator", "human"):
            raise Fault(403, "仅在席人类成员可参与结论签收（AI 席位无签收权）")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已定稿结束（{row['status']}）")

        cur_rev = int(_row_get(row, "conclusion_revision", 0))
        if cur_rev <= 0 or not _row_get(row, "draft_conclusion_json", None):
            raise Fault(409, "当前尚无待签收的结论草案")
        if expected_rev is not None and expected_rev != cur_rev:
            raise Fault(409, f"结论草案已更新至第 {cur_rev} 版，请基于最新版重签")

        now = timestamp()
        conn.execute(
            """INSERT INTO roundtable_signoffs(
                roundtable_id, conclusion_revision, actor, decision,
                dissent_text, reserved_points_json, signature, signed_at
            ) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(roundtable_id, conclusion_revision, actor) DO UPDATE SET
                decision=excluded.decision,
                dissent_text=excluded.dissent_text,
                reserved_points_json=excluded.reserved_points_json,
                signature=excluded.signature,
                signed_at=excluded.signed_at""",
            (rt_id, cur_rev, actor, decision, dissent_text, as_json(reserved_points), signature, now),
        )
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        summary = _compute_signoff_summary(row, parts, signoffs, store=store)
        conn.execute("COMMIT")

    _emit_event(
        "roundtable.signed",
        {
            "roundtable_id": rt_id,
            "revision": cur_rev,
            "actor": actor,
            "decision": decision,
            "ready_to_finalize": summary["ready_to_finalize"],
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )

    if auto_finalize and summary["ready_to_finalize"] and _row_get(row, "signoff_policy", "all_active_humans") == "all_active_humans":
        return finalize_roundtable(store, row["moderator"], rt_id, {}, server=server)

    return _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )


def finalize_roundtable(store, actor, rt_id, data=None, *, server=None):
    """Lock the pending conclusion draft into `conclusion_json` and transition to `converged`/`closed`."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    data = data or {}
    if data.keys() - {"close"}:
        raise Fault(400, "定稿请求仅允许 close 字段")

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_access_roundtable(store, conn, actor, row, parts):
            raise Fault(403, "你不是本圆桌在席成员")
        actor_ident = store._identity(actor)
        actor_seat = _is_active_participant(parts, actor)
        can_finalize = (
            actor_ident.get("role") == "user"
            and actor_seat is not None
            and (
                actor_seat["role"] == "moderator"
                or (actor == store.owner_id and store._is_coordinator(row["moderator"]))
            )
        )
        if not can_finalize:
            raise Fault(403, "仅在席人类主持人可执行最终定稿闭环")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}）")

        cur_rev = int(_row_get(row, "conclusion_revision", 0))
        draft_raw = _row_get(row, "draft_conclusion_json", None)
        if cur_rev <= 0 or not draft_raw:
            raise Fault(409, "当前尚无待定稿的结论草案")
        draft = json.loads(draft_raw)

        # Evaluate signoffs strictly over currently active humans via SQL JOIN.
        active_humans = _active_human_actors(parts, store=store)
        cur_rows = conn.execute(
            """SELECT s.* FROM roundtable_signoffs s
               JOIN roundtable_participants p
                 ON p.roundtable_id = s.roundtable_id AND p.actor = s.actor
               WHERE s.roundtable_id=? AND s.conclusion_revision=?
                 AND p.status='active' AND p.role IN ('moderator', 'human')""",
            (rt_id, cur_rev),
        ).fetchall()
        by_actor = {r["actor"]: r for r in cur_rows}
        policy = _row_get(row, "signoff_policy", "all_active_humans")
        now = timestamp()

        if policy == "all_active_humans":
            objected = [h for h in active_humans if (by_actor.get(h)["decision"] if h in by_actor else "pending") == "objected"]
            if objected:
                raise Fault(409, f"成员 {', '.join(objected)} 持反对意见（objected），当前 all_active_humans 策略下不能定稿")
            incomplete = [
                h for h in active_humans
                if (by_actor.get(h)["decision"] if h in by_actor else "pending") not in {"signed", "reserved"}
            ]
            if incomplete:
                raise Fault(409, f"以下在席人类尚未完成最新修订版签收（pending/stale）：{', '.join(incomplete)}")
        else:
            # moderator_final: moderator may finalize while preserving every other member's real decision verbatim!
            mod_row = by_actor.get(actor)
            if mod_row is None or mod_row["decision"] in {"pending", "stale"}:
                conn.execute(
                    """INSERT INTO roundtable_signoffs(
                        roundtable_id, conclusion_revision, actor, decision,
                        dissent_text, reserved_points_json, signature, signed_at
                    ) VALUES (?,?,?,'signed','','[]',NULL,?)
                    ON CONFLICT(roundtable_id, conclusion_revision, actor) DO UPDATE SET
                        decision='signed', signed_at=excluded.signed_at""",
                    (rt_id, cur_rev, actor, now),
                )
                cur_rows = conn.execute(
                    """SELECT s.* FROM roundtable_signoffs s
                       JOIN roundtable_participants p
                         ON p.roundtable_id = s.roundtable_id AND p.actor = s.actor
                       WHERE s.roundtable_id=? AND s.conclusion_revision=?
                         AND p.status='active' AND p.role IN ('moderator', 'human')""",
                    (rt_id, cur_rev),
                ).fetchall()
                by_actor = {r["actor"]: r for r in cur_rows}

        # Aggregate preserved dissents from draft + all reserved/objected human signoffs.
        merged_dissents = list(draft.get("dissents") or [])
        existing_pairs = {(d.get("actor"), d.get("point")) for d in merged_dissents if isinstance(d, dict)}
        frozen_signoffs = []
        for h in active_humans:
            sr = by_actor.get(h)
            if sr is None:
                frozen_signoffs.append({
                    "actor": h,
                    "decision": "pending",
                    "dissent_text": "",
                    "reserved_points": [],
                    "signed_at": None,
                })
                continue
            item = _serialize_signoff(sr)
            frozen_signoffs.append({
                "actor": item["actor"],
                "decision": item["decision"],
                "dissent_text": item["dissent_text"],
                "reserved_points": item["reserved_points"],
                "signed_at": item["signed_at"],
            })
            if item["decision"] in {"reserved", "objected"}:
                if item["dissent_text"] and (h, item["dissent_text"]) not in existing_pairs:
                    merged_dissents.append({"actor": h, "point": item["dissent_text"]})
                    existing_pairs.add((h, item["dissent_text"]))
                for pt in item["reserved_points"]:
                    if (h, pt) not in existing_pairs:
                        merged_dissents.append({"actor": h, "point": pt})
                        existing_pairs.add((h, pt))

        want_close = _parse_bool_flag(data, "close", bool(draft.get("close", False)))
        final_status = "closed" if want_close else "converged"
        conclusion = {
            "revision": cur_rev,
            "decision": draft["decision"],
            "consensus": list(draft.get("consensus") or []),
            "dissents": merged_dissents,
            "signoff_policy": policy,
            "signoffs": frozen_signoffs,
            "proposed_by": draft.get("proposed_by", actor),
            "signed_by": actor,
            "finalized_by": actor,
            "signed_at": now,
            "finalized_at": now,
        }
        conn.execute(
            """UPDATE roundtables
               SET status=?, conclusion_json=?, draft_conclusion_json=NULL,
                   next_speaker=NULL, concluded_at=?, updated_at=?
               WHERE id=?""",
            (final_status, as_json(conclusion), now, now, rt_id),
        )
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    result = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    _emit_event(
        "roundtable.concluded",
        {
            "roundtable_id": rt_id,
            "status": final_status,
            "revision": cur_rev,
            "signed_by": actor,
            "signoff_policy": policy,
            "dissent_count": len(merged_dissents),
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return result


def verify_roundtable(store, actor, rt_id, data, *, server=None, state=None, catalog_path=None):
    """Execute an allowlisted read-only sandbox verification on a bound project and persist evidence."""
    from . import roundtable_orchestrator

    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    allowed = {"project", "command", "timeout", "emit_turn", "key"}
    if data.keys() - allowed:
        raise Fault(400, "沙箱核验请求包含未允许字段")
    command = data.get("command")
    if command is None:
        raise Fault(400, "缺少核验命令 command")
    timeout = data.get("timeout", roundtable_orchestrator.DEFAULT_VERIFY_TIMEOUT)
    if type(timeout) is not int or not (1 <= timeout <= roundtable_orchestrator.MAX_VERIFY_TIMEOUT):
        raise Fault(400, f"timeout 须为 1 至 {roundtable_orchestrator.MAX_VERIFY_TIMEOUT} 的整数秒")
    emit_turn = bool(data.get("emit_turn", True))
    req_key = _req_key(data)

    roundtable_orchestrator.validate_verify_command(command)

    with closing(store._connect()) as conn:
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_facilitate(store, actor, row, conn=conn, parts=parts):
            raise Fault(403, "仅圆桌在席主持人或受邀授权统筹官可执行只读沙箱核验")
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}），不能追加核验")
        scope = row["scope"]
        bindings = json.loads(_row_get(row, "project_bindings_json", "[]"))

    if not bindings:
        raise Fault(400, "本圆桌尚未绑定项目库，请先绑定项目后再执行只读核验")

    raw_project = string(data, "project", required=False, limit=80)
    bound_map = {b["alias"].casefold(): b["alias"] for b in bindings}
    if not raw_project:
        if len(bindings) == 1:
            project = bindings[0]["alias"]
        else:
            raise Fault(400, "本圆桌绑定了多个项目，请明确指定 project")
    else:
        _clean(raw_project, "project")
        matched = bound_map.get(raw_project.casefold())
        if not matched:
            raise Fault(400, f"项目 {raw_project} 不在本圆桌绑定列表中")
        project = matched

    effective_state = state if state is not None else (getattr(server, "state", None) if server is not None else None)
    effective_catalog = catalog_path if catalog_path is not None else (
        getattr(server, "project_catalog_path", None) if server is not None else None
    )
    _, project_dir = roundtable_orchestrator.resolve_project_dir(
        scope, project, state=effective_state, catalog_path=effective_catalog
    )
    if project_dir is None:
        raise Fault(400, f"找不到绑定项目 {project} 的本机目录映射，请先在项目目录表中登记")

    ev = roundtable_orchestrator.run_sandbox_verify(project, project_dir, command, timeout=timeout)
    summary = roundtable_orchestrator.scrub_private_text(ev["summary"], extra_paths=(project_dir,))[:400]
    stdout_excerpt = roundtable_orchestrator.truncate_utf8(
        roundtable_orchestrator.scrub_private_text(ev["stdout_excerpt"], extra_paths=(project_dir,)),
        MAX_VERIFICATION_STDOUT_BYTES,
    )
    _clean(summary, "verification.summary")
    if stdout_excerpt:
        _clean(stdout_excerpt, "verification.stdout_excerpt")

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, _, _, _, _ = _load_roundtable(conn, rt_id)
        if row["status"] in {"converged", "closed"}:
            raise Fault(409, f"本圆桌已结束（{row['status']}），不能追加核验")
        ver_id = uid()
        now = timestamp()
        conn.execute(
            """INSERT INTO roundtable_verifications(
                id, roundtable_id, project, command, exit_code, summary, stdout_excerpt, created_by, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?)""",
            (ver_id, rt_id, ev["project"], ev["command"], ev["exit_code"], summary, stdout_excerpt, actor, now),
        )
        if emit_turn:
            turn_key = f"verify-{req_key}"[:MAX_KEY_LEN]
            existing = conn.execute(
                "SELECT 1 FROM roundtable_turns WHERE roundtable_id=? AND actor=? AND request_key=?",
                (rt_id, actor, turn_key),
            ).fetchone()
            if existing is None:
                seq = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 FROM roundtable_turns WHERE roundtable_id=?",
                    (rt_id,),
                ).fetchone()[0]
                excerpt_preview = stdout_excerpt[:1600]
                turn_text = summary if not excerpt_preview else f"{summary}\n{excerpt_preview}"
                turn_text = roundtable_orchestrator.scrub_private_text(turn_text, extra_paths=(project_dir,))[:MAX_TURN_CHARS]
                conn.execute(
                    """INSERT INTO roundtable_turns(
                        id, roundtable_id, seq, round_number, actor, role, stance, text, reply_to,
                        on_behalf_of, mentions_json, target_actors_json, approval_state,
                        approved_by, approved_at, redacted, excluded_from_context,
                        text_gzip, byte_size, request_key, created_at
                    ) VALUES (?,?,?,?,?,'moderator','verification',?,NULL,NULL,'[]','[]','published',NULL,NULL,0,0,NULL,?,?,?)""",
                    (uid(), rt_id, seq, row["round_number"], actor, turn_text, len(turn_text.encode("utf-8")), turn_key, now),
                )
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    ver_dict = {
        "id": ver_id,
        "roundtable_id": rt_id,
        "project": ev["project"],
        "command": ev["command"],
        "exit_code": ev["exit_code"],
        "summary": summary,
        "stdout_excerpt": stdout_excerpt,
        "created_by": actor,
        "created_at": now,
    }
    rt_dict = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    _emit_event(
        "roundtable.verified",
        {
            "roundtable_id": rt_id,
            "verification_id": ver_id,
            "project": ev["project"],
            "command": ev["command"],
            "exit_code": ev["exit_code"],
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    return {"verification": ver_dict, "roundtable": rt_dict}


def list_verifications(store, actor, rt_id):
    rt = get_roundtable(store, actor, rt_id)
    return {"roundtable_id": rt["id"], "verifications": rt.get("verifications", [])}


def orchestrate(store, actor, rt_id, data, *, server=None, driver=None, state=None, catalog_path=None):
    from . import roundtable_orchestrator

    setup(store)
    return roundtable_orchestrator.orchestrate_roundtable(
        store,
        actor,
        rt_id,
        data,
        driver=driver,
        server=server,
        state=state,
        catalog_path=catalog_path,
    )


def spawn_dispatch(store, actor, rt_id, data, *, server=None):
    """Decision 4A: spawn a separate dispatch thread/task (or handoff) cross-referenced to this roundtable."""
    setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    if data.keys() - {"target", "goal", "acceptance", "note", "key"}:
        raise Fault(400, "转派单包含未允许字段")
    target = string(data, "target", required=True, limit=64)
    goal = _clean(string(data, "goal", required=True, limit=1500), "goal")
    acceptance = _clean(string(data, "acceptance", required=False, limit=1000), "acceptance") or "按圆桌收敛结论交付回执"
    note = _clean(string(data, "note", required=False, limit=400), "note")
    req_key = _req_key(data)

    with closing(store._connect()) as conn:
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_facilitate(store, actor, row, conn=conn, parts=parts):
            raise Fault(403, "仅圆桌在席主持人或受邀授权统筹官可从圆桌引用发起独立派活单")
        scope = row["scope"]
        topic = row["topic"]
        part_actors = _event_actors(parts)

    thread_res = store.handle(actor, "POST", "/api/threads", {
        "title": f"[圆桌转派] {topic[:48]}",
        "scope": scope,
        "key": f"rt-thread-{rt_id}-{req_key}"[:160],
    })
    thread_id = thread_res["id"]
    task_res = store.handle(actor, "POST", f"/api/threads/{thread_id}/tasks", {
        "target": target,
        "goal": goal,
        "hint": note or f"圆桌 {rt_id[:8]} 收敛决议转派",
        "context": f"来源圆桌：{rt_id}｜议题：{topic}" + (f"｜说明：{note}" if note else ""),
        "acceptance": acceptance,
        "action": "inspect",
        "version": f"roundtable-{rt_id[:8]}",
        "key": f"rt-task-{rt_id}-{req_key}"[:160],
    })
    task_id = task_res["id"]

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = timestamp()
        link_id = uid()
        conn.execute(
            """INSERT INTO roundtable_links(
                id, roundtable_id, link_kind, target_thread_id, target_task_id, note, created_by, created_at
            ) VALUES (?,?,'dispatch_task',?,?,?,?,?)""",
            (link_id, rt_id, thread_id, task_id, note or goal[:120], actor, now),
        )
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        conn.execute("COMMIT")
    _emit_event(
        "roundtable.spawned",
        {"roundtable_id": rt_id, "count": 1, "link_ids": [link_id]},
        server=server,
        actors=part_actors,
        strict_actors=True,
    )
    return {
        "link_id": link_id,
        "roundtable_id": rt_id,
        "thread_id": thread_id,
        "task_id": task_id,
        "target": target,
        "goal": goal,
    }


def spawn_batch(store, actor, rt_id, data, *, server=None):
    """Atomically spawn multiple project-matched dispatch tasks or structured handoffs linked to this roundtable."""
    setup(store)
    handoff_ledger.setup(store)
    store.check_access(actor)
    try:
        rt_id = canonical_id(rt_id)
    except Exception as exc:
        raise Fault(400, "roundtable_id 格式无效") from exc
    allowed_top = {"items", "key"}
    if data.keys() - allowed_top:
        raise Fault(400, "批量转派包含未允许字段")
    raw_items = data.get("items")
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= MAX_BATCH_ITEMS):
        raise Fault(400, f"items 须为 1 至 {MAX_BATCH_ITEMS} 条待转派项列表")
    req_key = _req_key(data)

    with closing(store._connect()) as conn:
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_facilitate(store, actor, row, conn=conn, parts=parts):
            raise Fault(403, "仅圆桌在席主持人或受邀授权统筹官可从圆桌批量转派项目单或交接单")
        scope = row["scope"]
        topic = row["topic"]
        bindings = json.loads(_row_get(row, "project_bindings_json", "[]"))

    bound_by_key = {b["alias"].casefold(): b for b in bindings}
    default_project = bindings[0]["alias"] if bindings else ""

    allowed_item_fields = {
        "kind", "target", "project", "goal", "acceptance", "note", "acceptor_id",
        "gave", "withheld", "next_steps", "storage_scope", "branch", "commit_ref",
    }
    prepared = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict) or item.keys() - allowed_item_fields:
            raise Fault(400, f"items[{idx}] 包含未允许字段或格式无效")
        kind = item.get("kind", "dispatch_task")
        if not isinstance(kind, str) or kind not in {"dispatch_task", "handoff"}:
            raise Fault(400, f"items[{idx}].kind 须为 dispatch_task 或 handoff")
        target = string(item, "target", required=True, limit=64)
        ident = store.identities.get(target)
        if not ident:
            raise Fault(404, f"items[{idx}] 找不到目标成员：{target}")
        if scope not in ident.get("scopes", []):
            raise Fault(403, f"items[{idx}] 目标成员 {target} 不在范围 {scope} 的授权内")
        if kind == "dispatch_task" and ident.get("role") != "agent":
            raise Fault(403, f"items[{idx}] 派活单目标必须是 Agent 成员：{target}")
        if kind == "handoff" and target == actor:
            raise Fault(400, f"items[{idx}] 交接发起方与接收方不能相同")

        raw_proj = string(item, "project", required=False, limit=80)
        project = raw_proj or default_project
        if project:
            if not PROJECT_ALIAS_RE.fullmatch(project):
                raise Fault(400, f"items[{idx}].project 项目别名格式无效")
            _clean(project, f"items[{idx}].project")
        elif kind == "handoff":
            raise Fault(400, f"items[{idx}] 为 handoff 时须提供 project 或先为圆桌绑定项目")

        matched_binding = bound_by_key.get(project.casefold()) if project else None
        if matched_binding:
            project = matched_binding["alias"]

        goal_limit = 1000 if kind == "handoff" else 1500
        goal = _clean(string(item, "goal", required=True, limit=goal_limit), f"items[{idx}].goal")
        acceptance = _clean(string(item, "acceptance", required=False, limit=1000), f"items[{idx}].acceptance")
        note = _clean(string(item, "note", required=False, limit=400), f"items[{idx}].note")
        acceptor_id = string(item, "acceptor_id", required=False, limit=128) or None

        entry = {
            "kind": kind,
            "target": target,
            "project": project,
            "project_matched": bool(matched_binding),
            "goal": goal,
            "acceptance": acceptance or "按圆桌收敛结论交付回执",
            "note": note,
            "acceptor_id": acceptor_id,
        }

        if kind == "handoff":
            branch = _clean(
                string(item, "branch", required=False, limit=120) or (matched_binding["branch"] if matched_binding else ""),
                f"items[{idx}].branch",
            )
            commit_ref = _clean(string(item, "commit_ref", required=False, limit=64), f"items[{idx}].commit_ref")
            raw_gave = item.get("gave")
            if raw_gave is None:
                raw_gave = [{
                    "kind": "decisions",
                    "summary": f"来自圆桌 {rt_id[:8]}（{topic[:120]}）：{goal[:300]}",
                }]
            gave, gave_json = handoff_ledger._validate_gave(raw_gave, allow_empty=False)
            raw_withheld = item.get("withheld")
            if raw_withheld is None:
                raw_withheld = [{
                    "item": "圆桌过程讨论与未定稿草稿",
                    "reason": "按需最小披露，仅交付已确认目标与必要决议",
                }]
            withheld, withheld_json = handoff_ledger._validate_withheld(raw_withheld)
            next_steps, next_steps_json = handoff_ledger._validate_string_list(
                item.get("next_steps"), f"items[{idx}].next_steps", required=False
            )
            storage_scope = handoff_ledger._validate_storage_scope(item.get("storage_scope"), default="task")
            entry.update(
                branch=branch,
                commit_ref=commit_ref,
                gave=gave,
                gave_json=gave_json,
                withheld=withheld,
                withheld_json=withheld_json,
                next_steps=next_steps,
                next_steps_json=next_steps_json,
                storage_scope=storage_scope,
            )
        prepared.append(entry)

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row, parts, _, _, _ = _load_roundtable(conn, rt_id)
        if not _can_facilitate(store, actor, row, conn=conn, parts=parts):
            raise Fault(403, "仅圆桌在席主持人或受邀授权统筹官可从圆桌批量转派项目单或交接单")
        cached = conn.execute(
            "SELECT result_json FROM roundtable_batches WHERE roundtable_id=? AND actor=? AND request_key=?",
            (rt_id, actor, req_key),
        ).fetchone()
        if cached is not None:
            saved = json.loads(cached["result_json"])
            row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
            cards, comps, signoffs = _load_extended(conn, rt_id)
            conn.execute("COMMIT")
            saved["roundtable"] = _serialize(
                row, parts, turns, links, vers,
                cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
            )
            return saved

        sender_ident = store._identity(actor)
        store.require_grant(conn, actor, sender_ident)
        now = timestamp()
        spawned = []

        for idx, item in enumerate(prepared):
            target = item["target"]
            project = item["project"]
            goal = item["goal"]
            note = item["note"]
            proj_tag = f"[{project}] " if project else ""

            if item["kind"] == "dispatch_task":
                thread_id = uid()
                title = f"[圆桌转派] {proj_tag}{topic[:48]}"[:240]
                conn.execute(
                    "INSERT INTO threads(id,title,scope,actor,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                    (thread_id, title, scope, actor, now, now),
                )
                effective_acceptor = item["acceptor_id"] or ("saber" if actor == "saber" and target != "saber" else None)
                dispatch_body = {
                    "target": target,
                    "goal": goal,
                    "hint": project or note or "relay-sample",
                    "context": (
                        f"来源圆桌：{rt_id}｜议题：{topic}"
                        + (f"｜项目：{project}" if project else "")
                        + (f"｜说明：{note}" if note else "")
                    ),
                    "acceptance": item["acceptance"],
                    "action": "plan",
                    "version": f"roundtable-{rt_id[:8]}",
                }
                if effective_acceptor:
                    dispatch_body["acceptor_id"] = effective_acceptor
                task_res = store._dispatch(
                    conn,
                    actor,
                    {"id": thread_id, "scope": scope},
                    dispatch_body,
                )
                task_id = task_res["id"]
                link_id = uid()
                link_note = note or f"{proj_tag}{goal[:100]}"
                conn.execute(
                    """INSERT INTO roundtable_links(
                        id,roundtable_id,link_kind,target_thread_id,target_task_id,target_handoff_id,note,created_by,created_at
                    ) VALUES (?,?,'dispatch_task',?,?,NULL,?,?,?)""",
                    (link_id, rt_id, thread_id, task_id, link_note, actor, now),
                )
                spawned.append({
                    "kind": "dispatch_task",
                    "link_id": link_id,
                    "target": target,
                    "project": project,
                    "project_matched": item["project_matched"],
                    "thread_id": thread_id,
                    "task_id": task_id,
                    "goal": goal,
                })
            else:
                store.require_grant(conn, target, store.identities[target])
                thread_id = uid()
                title = f"[交接] {project}：{goal[:60]}"[:240]
                conn.execute(
                    "INSERT INTO threads(id,title,scope,actor,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                    (thread_id, title, scope, actor, now, now),
                )
                handoff_id = uid()
                item_req_key = f"rt-batch-{rt_id[:8]}-{req_key}-{idx}"[:160]
                conn.execute(
                    """INSERT INTO structured_handoffs(
                        id,thread_id,scope,project,from_actor,to_actor,goal,branch,commit_ref,
                        gave_json,withheld_json,next_steps_json,storage_scope,status,archived,
                        request_key,created_at,updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'open',0,?,?,?)""",
                    (
                        handoff_id, thread_id, scope, project, actor, target, goal,
                        item["branch"], item["commit_ref"], item["gave_json"], item["withheld_json"],
                        item["next_steps_json"], item["storage_scope"], item_req_key, now, now,
                    ),
                )
                if item["storage_scope"] == "project":
                    handoff_ledger._insert_project_memory(
                        conn, scope=scope, project=project, handoff_id=handoff_id,
                        author=actor, items=item["gave"], now=now,
                    )
                audit = (
                    f"圆桌批量结构化交接 [{project}] → {target}：{goal}"
                    f"（交付 {len(item['gave'])} 项，扣留 {len(item['withheld'])} 项，入库={item['storage_scope']}）"
                )
                store._message(
                    conn, thread_id, "chat", actor, audit, target=target,
                    details={
                        "via": "structured-handoff", "handoff_id": handoff_id, "project": project,
                        "storage_scope": item["storage_scope"], "gave_count": len(item["gave"]),
                        "withheld_count": len(item["withheld"]), "roundtable_short": rt_id[:8],
                    },
                )
                link_id = uid()
                link_note = note or f"[{project}] {goal[:100]}"
                conn.execute(
                    """INSERT INTO roundtable_links(
                        id,roundtable_id,link_kind,target_thread_id,target_task_id,target_handoff_id,note,created_by,created_at
                    ) VALUES (?,?,'handoff',?,NULL,?,?,?,?)""",
                    (link_id, rt_id, thread_id, handoff_id, link_note, actor, now),
                )
                spawned.append({
                    "kind": "handoff",
                    "link_id": link_id,
                    "target": target,
                    "project": project,
                    "project_matched": item["project_matched"],
                    "thread_id": thread_id,
                    "handoff_id": handoff_id,
                    "goal": goal,
                })

        payload_core = {"roundtable_id": rt_id, "count": len(spawned), "items": spawned}

        conn.execute(
            "INSERT INTO roundtable_batches(roundtable_id,actor,request_key,result_json,created_at) VALUES (?,?,?,?,?)",
            (rt_id, actor, req_key, as_json(payload_core), now),
        )
        conn.execute("UPDATE roundtables SET updated_at=? WHERE id=?", (now, rt_id))
        row, parts, turns, links, vers = _load_roundtable(conn, rt_id)
        cards, comps, signoffs = _load_extended(conn, rt_id)
        conn.execute("COMMIT")

    _emit_event(
        "roundtable.spawned",
        {
            "roundtable_id": rt_id,
            "count": len(spawned),
            "link_ids": [s["link_id"] for s in spawned],
        },
        server=server,
        actors=_event_actors(parts),
        strict_actors=True,
    )
    payload_core["roundtable"] = _serialize(
        row, parts, turns, links, vers,
        cards=cards, compactions=comps, signoffs=signoffs, viewer=actor, store=store,
    )
    return payload_core


def handle(server, actor, method, path, data, query=""):
    if server.worker_only:
        raise Fault(403, "圆桌接口仅面向已认证协作成员与本机协作台")
    store = server.store
    parts = [p for p in path.strip("/").split("/") if p]
    if parts == ["api", "roundtables"]:
        if method == "GET":
            return list_roundtables(store, actor, query)
        if method == "POST":
            return create_roundtable(store, actor, data, server=server)
        raise Fault(405, "不支持的请求方法")
    if parts == ["api", "roundtables", "redeem-invite"]:
        if method == "POST":
            return redeem_invite(store, actor, data, server=server)
        raise Fault(405, "不支持的请求方法")
    if len(parts) == 3 and method == "GET":
        return get_roundtable(store, actor, parts[2])
    if len(parts) == 4 and method == "GET":
        rt_id, sub = parts[2], parts[3]
        if sub == "verifications":
            return list_verifications(store, actor, rt_id)
        if sub == "cards":
            return list_context_cards(store, actor, rt_id)
    if len(parts) == 5 and method == "GET" and parts[3] == "cards":
        return get_context_card(store, actor, parts[2], parts[4])
    if len(parts) == 5 and method == "PATCH" and parts[3] == "participants":
        return update_participant_policy(store, actor, parts[2], parts[4], data, server=server)
    if len(parts) == 4 and method == "POST":
        rt_id, action = parts[2], parts[3]
        if action == "turns":
            return add_turn(store, actor, rt_id, data, server=server)
        if action == "interject":
            return interject(store, actor, rt_id, data, server=server)
        if action == "conclude":
            return conclude_roundtable(store, actor, rt_id, data, server=server)
        if action == "signoff":
            return sign_roundtable(store, actor, rt_id, data, server=server)
        if action == "finalize":
            return finalize_roundtable(store, actor, rt_id, data, server=server)
        if action == "invites":
            return create_invite(store, actor, rt_id, data, server=server)
        if action == "participants":
            return invite_participant(store, actor, rt_id, data, server=server)
        if action == "leave":
            return leave_roundtable(store, actor, rt_id, data, server=server)
        if action == "cards":
            return add_context_card(store, actor, rt_id, data, server=server)
        if action == "compact":
            return compact_roundtable(store, actor, rt_id, data, server=server)
        if action == "command-discuss":
            from . import roundtable_orchestrator
            return roundtable_orchestrator.command_discuss(store, actor, rt_id, data, server=server)
        if action == "spawn-dispatch":
            return spawn_dispatch(store, actor, rt_id, data, server=server)
        if action == "orchestrate":
            return orchestrate(store, actor, rt_id, data, server=server)
        if action == "verify":
            return verify_roundtable(store, actor, rt_id, data, server=server)
        if action == "spawn-batch":
            return spawn_batch(store, actor, rt_id, data, server=server)
    if len(parts) == 6 and method == "POST":
        rt_id, group, item_id, action = parts[2], parts[3], parts[4], parts[5]
        if group == "participants" and action == "remove":
            return remove_participant(store, actor, rt_id, item_id, data, server=server)
        if group == "turns" and action == "approve":
            return approve_pending_turn(store, actor, rt_id, item_id, server=server)
        if group == "turns" and action == "reject":
            return reject_pending_turn(store, actor, rt_id, item_id, server=server)
        if group == "turns" and action == "redact":
            return redact_turn(store, actor, rt_id, item_id, data, server=server)
        if group == "cards" and action == "withdraw":
            return withdraw_context_card(store, actor, rt_id, item_id, server=server)
        if group == "cards" and action == "pin":
            return pin_context_card(store, actor, rt_id, item_id, data, server=server)
    raise Fault(404, "找不到该圆桌接口路径")
