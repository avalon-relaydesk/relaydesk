"""Schema-enforced structured project handoffs with holder judgment and task/project memory boundaries.

Implements the four information-passing rules directly on the interface:
1. Default zero-sharing: only explicitly declared `gave` items reach the designated recipient.
2. Explicit need: context pull requests must declare structured `need` items and `purpose`.
3. Holder judgment: every delivery must declare both `gave` and `withheld` (what was omitted and why).
4. One-task-one-use: `storage_scope="task"` packets auto-archive on finish; only explicit
   `storage_scope="project"` items enter reusable project memory.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import parse_qs

from .cloud_actor import canonical_id
from .public_text import PRIVATE_MATERIAL
from .store import Fault, as_json, string, timestamp, uid


VALID_KINDS = frozenset({
    "status", "decisions", "files", "diff", "blockers",
    "commands", "verification", "architecture", "constraints",
})
STORAGE_SCOPES = frozenset({"task", "project"})
DECISIONS = frozenset({"granted", "partial", "denied"})
FINISH_STATUSES = frozenset({"completed", "handed_back", "blocked", "cancelled"})
PROJECT_RE = re.compile(r"^[a-zA-Z0-9\u4e00-\u9fff][a-zA-Z0-9\u4e00-\u9fff._:/ -]{0,79}$")
MAX_PACKET_BYTES = 32 * 1024
MAX_ITEMS = 24
MAX_KEY_LEN = 160
DEFAULT_LEASE_SECONDS = 30 * 60
MAX_PROJECT_MEMORY_SUMMARY_CHARS = 600
VAULT_AUTO_OFFLOAD_CHARS = 500

PROJECT_MEMORY_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("doc_key", "TEXT NOT NULL DEFAULT ''"),
    ("version", "INTEGER NOT NULL DEFAULT 1"),
    ("title", "TEXT NOT NULL DEFAULT ''"),
    ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("file_path", "TEXT NOT NULL DEFAULT ''"),
    ("mime_type", "TEXT NOT NULL DEFAULT 'text/markdown'"),
    ("sha256", "TEXT NOT NULL DEFAULT ''"),
    ("size_bytes", "INTEGER NOT NULL DEFAULT 0"),
    ("origin_node_id", "TEXT NOT NULL DEFAULT ''"),
    ("thread_id", "TEXT NOT NULL DEFAULT ''"),
    ("superseded_by", "TEXT NOT NULL DEFAULT ''"),
    ("status", "TEXT NOT NULL DEFAULT 'active'"),
    ("updated_at", "TEXT NOT NULL DEFAULT ''"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS structured_handoffs (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id),
    scope TEXT NOT NULL,
    project TEXT NOT NULL,
    from_actor TEXT NOT NULL,
    to_actor TEXT NOT NULL,
    coordinator_actor TEXT,
    goal TEXT NOT NULL,
    branch TEXT NOT NULL DEFAULT '',
    commit_ref TEXT NOT NULL DEFAULT '',
    gave_json TEXT NOT NULL,
    withheld_json TEXT NOT NULL,
    next_steps_json TEXT NOT NULL,
    storage_scope TEXT NOT NULL CHECK (storage_scope IN ('task', 'project')),
    status TEXT NOT NULL CHECK (status IN ('open', 'taken', 'completed', 'handed_back', 'blocked', 'cancelled')),
    lease TEXT,
    lease_until REAL,
    archived INTEGER NOT NULL DEFAULT 0,
    receipt_json TEXT,
    request_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    taken_at TEXT,
    finished_at TEXT,
    UNIQUE(from_actor, request_key)
);
CREATE INDEX IF NOT EXISTS sh_inbox_idx ON structured_handoffs(to_actor, status, archived);
CREATE INDEX IF NOT EXISTS sh_from_idx ON structured_handoffs(from_actor, status);
CREATE INDEX IF NOT EXISTS sh_project_idx ON structured_handoffs(scope, project);

CREATE TABLE IF NOT EXISTS handoff_guidance (
    id TEXT PRIMARY KEY,
    handoff_id TEXT NOT NULL REFERENCES structured_handoffs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('context', 'correction')),
    text TEXT NOT NULL,
    request_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    acknowledged_at TEXT,
    UNIQUE(handoff_id, request_key)
);

CREATE TABLE IF NOT EXISTS handoff_context_requests (
    id TEXT PRIMARY KEY,
    handoff_id TEXT NOT NULL REFERENCES structured_handoffs(id),
    requester TEXT NOT NULL,
    holder TEXT NOT NULL,
    need_json TEXT NOT NULL,
    purpose TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'granted', 'partial', 'denied', 'archived')),
    gave_json TEXT,
    withheld_json TEXT,
    storage_scope TEXT CHECK (storage_scope IN ('task', 'project')),
    archived INTEGER NOT NULL DEFAULT 0,
    request_key TEXT NOT NULL,
    deliver_key TEXT,
    created_at TEXT NOT NULL,
    answered_at TEXT,
    UNIQUE(handoff_id, requester, request_key)
);
CREATE INDEX IF NOT EXISTS hcr_holder_idx ON handoff_context_requests(holder, status);
CREATE INDEX IF NOT EXISTS hcr_handoff_idx ON handoff_context_requests(handoff_id);

CREATE TABLE IF NOT EXISTS project_memory (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    project TEXT NOT NULL,
    source_handoff_id TEXT REFERENCES structured_handoffs(id),
    author TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    doc_key TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    file_path TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT 'text/markdown',
    sha256 TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    origin_node_id TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL DEFAULT '',
    superseded_by TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS pm_scope_proj_idx ON project_memory(scope, project, created_at);

CREATE TABLE IF NOT EXISTS vault_blobs (
    sha256 TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'text/markdown',
    rel_path TEXT NOT NULL,
    origin_node_id TEXT NOT NULL DEFAULT '',
    ref_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_accessed_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS message_attachments (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL DEFAULT '',
    doc_id TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    rel_path TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ma_message_idx ON message_attachments(message_id);
CREATE INDEX IF NOT EXISTS ma_thread_idx ON message_attachments(thread_id);
CREATE INDEX IF NOT EXISTS ma_sha_idx ON message_attachments(sha256);

CREATE TABLE IF NOT EXISTS bound_projects (
    project_alias TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    allow_mirror INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_POST_MIGRATE_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS pm_scope_proj_status_upd_idx "
    "ON project_memory(scope, project, status, updated_at DESC, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS pm_dedup_sha_idx "
    "ON project_memory(scope, project, sha256, status)",
    "CREATE INDEX IF NOT EXISTS pm_doc_key_idx "
    "ON project_memory(scope, project, doc_key, version DESC)",
)

_FTS5_SCHEMA_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS project_memory_fts USING fts5(
    memory_id UNINDEXED,
    scope UNINDEXED,
    project UNINDEXED,
    title,
    summary,
    tags,
    tokens,
    tokenize='unicode61'
)
"""

try:
    from saber_agent.memory_fts import (
        build_fts5_match_query as _saber_build_fts5_match_query,
        score_text_match as _saber_score_text_match,
        tokenize_for_fts as _saber_tokenize_for_fts,
    )
except Exception:
    _saber_build_fts5_match_query = None
    _saber_score_text_match = None
    _saber_tokenize_for_fts = None


def _fallback_tokenize_for_fts(text: str) -> str:
    raw = str(text or "").strip().lower()
    if not raw:
        return ""
    tokens: list[str] = []
    for word in re.findall(r"\w+", raw):
        if word.isascii():
            tokens.append(word)
        else:
            chars = [ch for ch in word if not ch.isspace()]
            if len(chars) == 1:
                tokens.append(chars[0])
            else:
                for i in range(len(chars) - 1):
                    tokens.append(chars[i] + chars[i + 1])
    return " ".join(tokens)


def tokenize_memory_for_fts(text: str) -> str:
    """Tokenize bilingual/CJK text for project_memory_fts using saber_agent.memory_fts when available."""
    if _saber_tokenize_for_fts is not None:
        return _saber_tokenize_for_fts(text)
    return _fallback_tokenize_for_fts(text)


def build_memory_fts5_query(query: str) -> str:
    """Build an injection-safe FTS5 MATCH expression for bilingual/CJK queries."""
    if _saber_build_fts5_match_query is not None:
        return _saber_build_fts5_match_query(query)
    toks = _fallback_tokenize_for_fts(query).split()
    if not toks:
        return ""
    deduped = list(dict.fromkeys(toks))[:48]
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in deduped if t)


def score_memory_text_match(query: str, text: str, category: str = "") -> float:
    """Deterministic bilingual text relevance scorer (reuses saber_agent.memory_fts when available)."""
    if _saber_score_text_match is not None:
        return float(_saber_score_text_match(query, text, category))
    q = str(query or "").strip().lower()
    if not q:
        return 1.0
    hay = f"{category} {text}".lower()
    return 5.0 if q in hay else 0.0


def truncate_summary(text: str, *, max_chars: int = MAX_PROJECT_MEMORY_SUMMARY_CHARS, max_bytes: int | None = None) -> str:
    """Enforce bounded summary length (characters and optional UTF-8 byte ceiling)."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cap_chars = max(1, int(max_chars))
    if len(cleaned) > cap_chars:
        if cap_chars == 1:
            cleaned = cleaned[:1]
        else:
            cleaned = cleaned[: cap_chars - 1].rstrip() + "…"
    if max_bytes is not None:
        cap_bytes = max(1, int(max_bytes))
        if len(cleaned.encode("utf-8")) > cap_bytes:
            ellipsis = "…" if cap_bytes >= 4 else ""
            ellipsis_bytes = len(ellipsis.encode("utf-8"))
            budget = max(0, cap_bytes - ellipsis_bytes)
            out_chars: list[str] = []
            used = 0
            for ch in cleaned.rstrip("…"):
                cb = len(ch.encode("utf-8"))
                if used + cb > budget:
                    break
                out_chars.append(ch)
                used += cb
            cleaned = "".join(out_chars).rstrip() + ellipsis
            while cleaned and len(cleaned.encode("utf-8")) > cap_bytes:
                cleaned = cleaned[:-1]
    return cleaned


def _parse_tags_json(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x).strip()]
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if str(x).strip()]
    except (ValueError, TypeError):
        pass
    return []


def has_project_memory_fts(conn: sqlite3.Connection) -> bool:
    """Return True if the project_memory_fts virtual table is available in this connection."""
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_memory_fts'"
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def delete_project_memory_fts(conn: sqlite3.Connection, memory_id: str) -> None:
    """Best-effort remove a row from project_memory_fts."""
    if not memory_id or not has_project_memory_fts(conn):
        return
    try:
        conn.execute("DELETE FROM project_memory_fts WHERE memory_id=?", (str(memory_id),))
    except sqlite3.Error:
        pass


def upsert_project_memory_fts(
    conn: sqlite3.Connection,
    *,
    memory_id: str,
    scope: str,
    project: str,
    title: str = "",
    summary: str = "",
    tags: list[str] | tuple[str, ...] = (),
    kind: str = "",
    extra_text: str = "",
) -> None:
    """Best-effort index/refresh an active project_memory row in project_memory_fts."""
    if not memory_id or not has_project_memory_fts(conn):
        return
    tags_str = " ".join(str(t).strip() for t in tags if str(t).strip())
    corpus = " ".join(part for part in (title, summary, tags_str, project, kind, extra_text) if part)
    tokens = tokenize_memory_for_fts(corpus)
    try:
        conn.execute("DELETE FROM project_memory_fts WHERE memory_id=?", (str(memory_id),))
        conn.execute(
            "INSERT INTO project_memory_fts(memory_id, scope, project, title, summary, tags, tokens) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (str(memory_id), str(scope), str(project), str(title), str(summary), tags_str, tokens),
        )
    except sqlite3.Error:
        pass


def _sync_missing_fts_rows(conn: sqlite3.Connection) -> None:
    if not has_project_memory_fts(conn):
        return
    try:
        rows = conn.execute(
            """
            SELECT id, scope, project, title, summary, tags_json, kind
            FROM project_memory
            WHERE status NOT IN ('migrated_legacy', 'superseded')
              AND id NOT IN (SELECT memory_id FROM project_memory_fts)
            """
        ).fetchall()
        for r in rows:
            upsert_project_memory_fts(
                conn,
                memory_id=r["id"],
                scope=r["scope"],
                project=r["project"],
                title=r["title"] or "",
                summary=r["summary"] or "",
                tags=_parse_tags_json(r["tags_json"]),
                kind=r["kind"] or "",
            )
    except sqlite3.Error:
        pass


def ensure_schema(conn: sqlite3.Connection) -> bool:
    """Idempotently create and migrate handoff/vault/project_memory tables on an open SQLite connection.

    Returns True when FTS5 (`project_memory_fts`) is available, False when falling back to LIKE.
    """
    in_tx = bool(conn.in_transaction)
    if not in_tx:
        conn.executescript(SCHEMA)
    else:
        for stmt in SCHEMA.split(";"):
            clean_stmt = stmt.strip()
            if clean_stmt:
                conn.execute(clean_stmt)

    sh_cols = {row["name"] for row in conn.execute("PRAGMA table_info(structured_handoffs)").fetchall()}
    pm_cols = {row["name"] for row in conn.execute("PRAGMA table_info(project_memory)").fetchall()}
    missing_pm_cols = [(col, spec) for col, spec in PROJECT_MEMORY_EXTRA_COLUMNS if col not in pm_cols]
    need_sh_coord = "coordinator_actor" not in sh_cols

    if need_sh_coord or missing_pm_cols:
        started_tx = False
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        try:
            if need_sh_coord:
                cols_now = {row["name"] for row in conn.execute("PRAGMA table_info(structured_handoffs)").fetchall()}
                if "coordinator_actor" not in cols_now:
                    conn.execute("ALTER TABLE structured_handoffs ADD COLUMN coordinator_actor TEXT")
            if missing_pm_cols:
                pm_now = {row["name"] for row in conn.execute("PRAGMA table_info(project_memory)").fetchall()}
                for col, spec in missing_pm_cols:
                    if col not in pm_now:
                        conn.execute(f"ALTER TABLE project_memory ADD COLUMN {col} {spec}")
            if started_tx:
                conn.execute("COMMIT")
        except BaseException:
            if started_tx and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    for idx_sql in _POST_MIGRATE_INDEXES:
        conn.execute(idx_sql)

    fts_ready = False
    try:
        conn.execute(_FTS5_SCHEMA_SQL)
        fts_ready = True
    except sqlite3.OperationalError:
        fts_ready = False

    if fts_ready:
        _sync_missing_fts_rows(conn)
    return fts_ready


_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple] = set()


def _handoff_db_key(store):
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


def setup(store):
    key = _handoff_db_key(store)
    if key is not None:
        with _INIT_LOCK:
            if key in _INITIALIZED_DBS:
                return
    with _INIT_LOCK:
        key = _handoff_db_key(store)
        if key is not None and key in _INITIALIZED_DBS:
            return
        with closing(store._connect()) as conn:
            ensure_schema(conn)
        final_key = _handoff_db_key(store)
        if final_key is not None:
            _INITIALIZED_DBS.add(final_key)


def _check_clean_text(value, label):
    if PRIVATE_MATERIAL.search(value):
        raise Fault(400, f"{label} 含私人凭据或敏感标记，请剔除后再交接")
    return value


def _req_key(data, field="key"):
    val = data.get(field)
    if val is None or val == "":
        return uid()
    if not isinstance(val, str) or not val.strip() or len(val) > MAX_KEY_LEN:
        raise Fault(400, f"字段 {field} 须为 1-{MAX_KEY_LEN} 字字符串")
    return val.strip()


def _validate_project(data):
    proj = string(data, "project", required=True, limit=80)
    if not PROJECT_RE.fullmatch(proj):
        raise Fault(400, "项目别名格式无效")
    return _check_clean_text(proj, "project")


def _validate_storage_scope(value, default="task"):
    if value is None:
        return default
    if not isinstance(value, str) or value not in STORAGE_SCOPES:
        raise Fault(400, "storage_scope 须为 task（一次一用）或 project（跨会话项目库）")
    return value


def _validate_gave(items, *, allow_empty=False):
    if not isinstance(items, list):
        raise Fault(400, "gave 必须是结构化条目列表")
    if not allow_empty and not items:
        raise Fault(400, "gave 不能为空，请明确列出实际交付的必要条目")
    if len(items) > MAX_ITEMS:
        raise Fault(400, f"gave 条目数不能超过 {MAX_ITEMS}")
    cleaned = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise Fault(400, f"gave[{idx}] 必须是 JSON 对象")
        if item.keys() - {"kind", "summary", "ref", "excerpt"}:
            raise Fault(400, f"gave[{idx}] 包含未允许字段")
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in VALID_KINDS:
            raise Fault(400, f"gave[{idx}].kind 须属于 {sorted(VALID_KINDS)}")
        summary = string(item, "summary", required=True, limit=2000)
        _check_clean_text(summary, f"gave[{idx}].summary")
        ref = string(item, "ref", required=False, limit=300)
        if ref:
            _check_clean_text(ref, f"gave[{idx}].ref")
        excerpt = string(item, "excerpt", required=False, limit=6000)
        if excerpt:
            _check_clean_text(excerpt, f"gave[{idx}].excerpt")
        entry = {"kind": kind, "summary": summary}
        if ref:
            entry["ref"] = ref
        if excerpt:
            entry["excerpt"] = excerpt
        cleaned.append(entry)
    encoded = as_json(cleaned)
    if len(encoded.encode("utf-8")) > MAX_PACKET_BYTES:
        raise Fault(400, f"gave 交付包超过 {MAX_PACKET_BYTES // 1024} KiB 上限，请按需精简而非全量转储")
    return cleaned, encoded


def _validate_withheld(items):
    # Explicitly required field (may be [] when holder explicitly confirms nothing withheld).
    if not isinstance(items, list):
        raise Fault(400, "withheld 为必填列表（写明未提供的信息及原因；无扣留请显式传 []）")
    if len(items) > MAX_ITEMS:
        raise Fault(400, f"withheld 条目数不能超过 {MAX_ITEMS}")
    cleaned = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.keys() - {"item", "reason"}:
            raise Fault(400, f"withheld[{idx}] 须包含 item 与 reason")
        what = string(item, "item", required=True, limit=300)
        reason = string(item, "reason", required=True, limit=500)
        _check_clean_text(what, f"withheld[{idx}].item")
        _check_clean_text(reason, f"withheld[{idx}].reason")
        cleaned.append({"item": what, "reason": reason})
    return cleaned, as_json(cleaned)


def _validate_need(items):
    if not isinstance(items, list) or not items:
        raise Fault(400, "need 必须为非空列表，逐项写明所需信息类别与范围")
    if len(items) > MAX_ITEMS:
        raise Fault(400, f"need 条目数不能超过 {MAX_ITEMS}")
    cleaned = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.keys() - {"kind", "description", "max_items", "cutoff"}:
            raise Fault(400, f"need[{idx}] 包含未允许字段")
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in VALID_KINDS:
            raise Fault(400, f"need[{idx}].kind 须属于 {sorted(VALID_KINDS)}")
        desc = string(item, "description", required=True, limit=1000)
        _check_clean_text(desc, f"need[{idx}].description")
        entry = {"kind": kind, "description": desc}
        if "max_items" in item and item["max_items"] is not None:
            mi = item["max_items"]
            if type(mi) is not int or not 1 <= mi <= 50:
                raise Fault(400, f"need[{idx}].max_items 须为 1-50 整数")
            entry["max_items"] = mi
        if "cutoff" in item and item["cutoff"] is not None:
            cutoff = string(item, "cutoff", required=True, limit=120)
            _check_clean_text(cutoff, f"need[{idx}].cutoff")
            entry["cutoff"] = cutoff
        cleaned.append(entry)
    return cleaned, as_json(cleaned)


def _validate_string_list(items, field, *, required=False, limit=16, item_limit=400):
    if items is None:
        if required:
            raise Fault(400, f"字段 {field} 必填")
        return [], "[]"
    if not isinstance(items, list) or len(items) > limit:
        raise Fault(400, f"字段 {field} 须为最多 {limit} 项的字符串列表")
    cleaned = []
    for idx, val in enumerate(items):
        if not isinstance(val, str) or not val.strip() or len(val) > item_limit:
            raise Fault(400, f"{field}[{idx}] 须为非空字符串且不超过 {item_limit} 字")
        cleaned.append(_check_clean_text(val.strip(), f"{field}[{idx}]"))
    return cleaned, as_json(cleaned)


def _row_to_context_request(row, *, include_archived_payload=False):
    archived = bool(row["archived"])
    gave = json.loads(row["gave_json"]) if row["gave_json"] else []
    withheld = json.loads(row["withheld_json"]) if row["withheld_json"] else []
    if archived and not include_archived_payload:
        gave = []
    return {
        "id": row["id"],
        "handoff_id": row["handoff_id"],
        "requester": row["requester"],
        "holder": row["holder"],
        "need": json.loads(row["need_json"]),
        "purpose": row["purpose"],
        "status": row["status"],
        "gave": gave,
        "withheld": withheld,
        "storage_scope": row["storage_scope"],
        "archived": archived,
        "created_at": row["created_at"],
        "answered_at": row["answered_at"],
    }


def _row_to_handoff(row, requests_rows=(), *, include_archived_payload=False):
    archived = bool(row["archived"])
    gave = json.loads(row["gave_json"])
    if archived and not include_archived_payload:
        gave = []
    coord = row["coordinator_actor"] if "coordinator_actor" in row.keys() else None
    return {
        "id": row["id"],
        "thread_id": row["thread_id"],
        "scope": row["scope"],
        "project": row["project"],
        "from_actor": row["from_actor"],
        "to_actor": row["to_actor"],
        "coordinator_actor": coord,
        "goal": row["goal"],
        "branch": row["branch"],
        "commit_ref": row["commit_ref"],
        "gave": gave,
        "withheld": json.loads(row["withheld_json"]),
        "next_steps": json.loads(row["next_steps_json"]),
        "storage_scope": row["storage_scope"],
        "status": row["status"],
        "archived": archived,
        "receipt": json.loads(row["receipt_json"]) if row["receipt_json"] else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "taken_at": row["taken_at"],
        "finished_at": row["finished_at"],
        "context_requests": [
            _row_to_context_request(r, include_archived_payload=include_archived_payload)
            for r in requests_rows
        ],
    }


def _is_active_scope_coordinator(store, actor, scope, *, conn=None):
    identity = store.identities.get(actor)
    if not identity or not store._is_coordinator(actor):
        return False
    if scope not in identity.get("scopes", ()):
        return False
    try:
        if conn is not None:
            store.require_grant(conn, actor, identity)
        else:
            store.check_access(actor)
    except Fault:
        return False
    return True


def _require_participant(store, actor, row, *, conn=None):
    coord = row["coordinator_actor"] if "coordinator_actor" in row.keys() else None
    if actor in {row["from_actor"], row["to_actor"], store.owner_id} or (coord and actor == coord):
        return
    if _is_active_scope_coordinator(store, actor, row["scope"], conn=conn):
        return
    raise Fault(403, "默认零共享：仅交接发起方、指定接收方、授权统筹官或机主可查看此交接单")


def _maybe_wake_structured_handoff(store, handoff):
    """Best-effort post-commit wake hook for a recipient with a local Codex wake config."""
    state_dir = getattr(store, "state_dir", None)
    if not state_dir:
        return {"woken": False, "reason": "no_state_dir"}
    to_actor = handoff.get("to_actor")
    if not to_actor:
        return {"woken": False, "reason": "no_recipient"}
    project_dir = None
    session = None
    try:
        handoff_dir = Path(state_dir) / "handoff"
        wake_cfg = handoff_dir / "wake-targets.json"
        if wake_cfg.is_file() and not wake_cfg.is_symlink():
            raw = json.loads(wake_cfg.read_text(encoding="utf-8"))
            entry = raw.get(to_actor) if isinstance(raw, dict) else None
            if isinstance(entry, dict) and entry.get("enabled", True):
                project_dir = entry.get("project_dir")
                session = entry.get("session")
        if not (project_dir and session) and os.environ.get("AVALON_HANDOFF_AUTO_WAKE") == "1":
            cat_path = handoff_dir / "linux-projects.json"
            if cat_path.is_file() and not cat_path.is_symlink():
                from .worker import Catalog
                catalog = Catalog(cat_path)
                proj, _ = catalog.resolve(handoff.get("scope", ""), handoff.get("project", ""))
                if proj and proj.codex_session:
                    project_dir = str(proj.path)
                    session = proj.codex_session
        if not (project_dir and session):
            return {"woken": False, "reason": "not_configured"}
        from . import native_wake
        status = native_wake.dispatch(
            project_dir,
            session,
            handoff["id"],
            kind="handoff",
            post=handoff["thread_id"],
            actor=to_actor,
            sender=handoff["from_actor"],
        )
        return {"woken": status in {"started", "queued", "sent"}, "status": status}
    except Exception:
        return {"woken": False, "reason": "error"}


def _row_to_project_memory(row) -> dict:
    keys = set(row.keys())
    tags = _parse_tags_json(row["tags_json"]) if "tags_json" in keys else []
    item = {
        "id": row["id"],
        "scope": row["scope"],
        "project": row["project"],
        "source_handoff_id": row["source_handoff_id"],
        "author": row["author"],
        "kind": row["kind"],
        "summary": row["summary"],
        "ref": row["ref"],
        "created_at": row["created_at"],
        "doc_key": row["doc_key"] if "doc_key" in keys else "",
        "version": int(row["version"]) if "version" in keys and row["version"] is not None else 1,
        "title": row["title"] if "title" in keys else "",
        "tags": tags,
        "file_path": row["file_path"] if "file_path" in keys else "",
        "mime_type": row["mime_type"] if "mime_type" in keys else "text/markdown",
        "sha256": row["sha256"] if "sha256" in keys else "",
        "size_bytes": int(row["size_bytes"]) if "size_bytes" in keys and row["size_bytes"] is not None else 0,
        "origin_node_id": row["origin_node_id"] if "origin_node_id" in keys else "",
        "thread_id": row["thread_id"] if "thread_id" in keys else "",
        "superseded_by": row["superseded_by"] if "superseded_by" in keys else "",
        "status": row["status"] if "status" in keys and row["status"] else "active",
        "updated_at": row["updated_at"] if "updated_at" in keys else "",
    }
    return item


def _insert_project_memory(
    conn,
    *,
    scope,
    project,
    handoff_id,
    author,
    items,
    now,
    store=None,
    thread_id="",
    title_hint="",
    mirror_queue=None,
):
    state_dir = getattr(store, "state_dir", None) if store is not None else None
    for entry in items:
        raw_summary = str(entry.get("summary") or "")
        raw_excerpt = str(entry.get("excerpt") or "")
        full_text = raw_summary if not raw_excerpt else f"{raw_summary}\n\n{raw_excerpt}"
        kind = str(entry.get("kind") or "status")
        ref = str(entry.get("ref") or "")

        if len(full_text) > VAULT_AUTO_OFFLOAD_CHARS and state_dir is not None:
            from . import vault as _vault

            digest_hint = hashlib.sha256(full_text.encode("utf-8")).hexdigest()[:12]
            base_title = str(title_hint or "").strip() or raw_summary.splitlines()[0][:120].strip() or f"{project} {kind}"
            title = f"[{kind}] {base_title}"[:240]
            item_doc_key = f"handoff-{kind}-{digest_hint}"
            offload_res = _vault.offload_project_memory_in_conn(
                conn,
                state_dir=Path(state_dir),
                scope=scope,
                project=project,
                author=author,
                kind=kind,
                title=title,
                content=full_text,
                summary=raw_summary,
                ref=ref,
                doc_key=item_doc_key,
                source_handoff_id=handoff_id,
                thread_id=thread_id,
                now=now,
            )
            if mirror_queue is not None and offload_res.get("mirror_job") is not None:
                mirror_queue.append(offload_res["mirror_job"])
            continue

        clean_summary = truncate_summary(raw_summary, max_chars=MAX_PROJECT_MEMORY_SUMMARY_CHARS)
        full_bytes = full_text.encode("utf-8")
        digest = hashlib.sha256(full_bytes).hexdigest()
        existing = conn.execute(
            "SELECT id FROM project_memory WHERE scope=? AND project=? AND sha256=? AND status='active' LIMIT 1",
            (scope, project, digest),
        ).fetchone()
        if existing is not None:
            continue
        mem_id = uid()
        clean_title = str(title_hint or "").strip()[:240]
        conn.execute(
            """
            INSERT INTO project_memory(
                id, scope, project, source_handoff_id, author, kind, summary, ref, created_at,
                doc_key, version, title, tags_json, file_path, mime_type, sha256, size_bytes,
                origin_node_id, thread_id, superseded_by, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', 1, ?, '[]', '', 'text/markdown', ?, ?, '', ?, '', 'active', ?)
            """,
            (
                mem_id,
                scope,
                project,
                handoff_id,
                author,
                kind,
                clean_summary,
                ref,
                now,
                clean_title,
                digest,
                len(full_bytes),
                str(thread_id or ""),
                now,
            ),
        )
        upsert_project_memory_fts(
            conn,
            memory_id=mem_id,
            scope=scope,
            project=project,
            title=clean_title,
            summary=clean_summary,
            kind=kind,
        )


def _run_post_commit_mirrors(store, mirror_queue) -> None:
    if not mirror_queue:
        return
    try:
        from . import vault as _vault
    except Exception:
        return
    for proj, filename, content_bytes in mirror_queue:
        try:
            _vault.mirror_to_bound_repo(store, proj, filename, content_bytes)
        except Exception:
            pass


def search_project_memory_rows(
    conn: sqlite3.Connection,
    *,
    scopes: list[str],
    project: str | None = None,
    scope: str | None = None,
    query: str = "",
    status: str = "active",
    include_all: bool = False,
    limit: int = 200,
) -> list[sqlite3.Row]:
    """Query project_memory with canonical ordering, status filtering, and FTS5 + LIKE fallback."""
    cap = max(1, min(200, int(limit or 200)))
    clauses: list[str] = []
    args: list = []
    if project:
        clauses.append("pm.project=?")
        args.append(project)
    if scope:
        clauses.append("pm.scope=?")
        args.append(scope)
    else:
        slots = ",".join("?" for _ in scopes)
        clauses.append(f"pm.scope IN ({slots})")
        args.extend(scopes)

    if not include_all:
        if status == "active":
            clauses.append("pm.status NOT IN ('migrated_legacy', 'superseded')")
        elif status != "all":
            clauses.append("pm.status=?")
            args.append(status)

    where_sql = " WHERE " + " AND ".join(clauses) if clauses else ""
    q_clean = str(query or "").strip()
    if not q_clean:
        return conn.execute(
            f"SELECT pm.* FROM project_memory pm{where_sql} "
            f"ORDER BY COALESCE(NULLIF(pm.updated_at, ''), pm.created_at) DESC, pm.rowid DESC LIMIT ?",
            [*args, cap],
        ).fetchall()

    # Search path: try FTS5 first (CJK bigram/trigram via saber_agent.memory_fts), then merge/fallback LIKE.
    scored: dict[str, tuple[float, str, int, sqlite3.Row]] = {}
    if has_project_memory_fts(conn):
        fts_expr = build_memory_fts5_query(q_clean)
        if fts_expr:
            try:
                fts_rows = conn.execute(
                    f"""
                    SELECT pm.*, pm.rowid AS _pm_rowid, bm25(project_memory_fts) AS _bm25
                    FROM project_memory_fts f
                    JOIN project_memory pm ON pm.id = f.memory_id
                    {where_sql} AND project_memory_fts MATCH ?
                    ORDER BY _bm25 ASC, COALESCE(NULLIF(pm.updated_at, ''), pm.created_at) DESC, pm.rowid DESC
                    LIMIT ?
                    """,
                    [*args, fts_expr, cap * 2],
                ).fetchall()
                for r in fts_rows:
                    bm25_sig = max(0.0, -float(r["_bm25"])) if r["_bm25"] is not None else 0.0
                    hay = f"{r['title']} {r['summary']} {r['tags_json']} {r['doc_key']}"
                    rel = score_memory_text_match(q_clean, hay, r["kind"]) + (1.6 * bm25_sig)
                    ts = r["updated_at"] or r["created_at"] or ""
                    scored[r["id"]] = (rel, ts, int(r["_pm_rowid"]), r)
            except sqlite3.Error:
                pass

    # Fallback / supplement via LIKE (handles FTS5 disabled environments or literal punctuation substrings).
    like_pat = f"%{q_clean}%"
    like_rows = conn.execute(
        f"""
        SELECT pm.*, pm.rowid AS _pm_rowid
        FROM project_memory pm
        {where_sql}
          AND (
              pm.title LIKE ? COLLATE NOCASE
              OR pm.summary LIKE ? COLLATE NOCASE
              OR pm.tags_json LIKE ? COLLATE NOCASE
              OR pm.doc_key LIKE ? COLLATE NOCASE
              OR pm.project LIKE ? COLLATE NOCASE
              OR pm.ref LIKE ? COLLATE NOCASE
          )
        ORDER BY COALESCE(NULLIF(pm.updated_at, ''), pm.created_at) DESC, pm.rowid DESC
        LIMIT ?
        """,
        [*args, like_pat, like_pat, like_pat, like_pat, like_pat, like_pat, cap * 2],
    ).fetchall()
    for r in like_rows:
        hay = f"{r['title']} {r['summary']} {r['tags_json']} {r['doc_key']} {r['project']}"
        rel = max(0.5, score_memory_text_match(q_clean, hay, r["kind"]))
        ts = r["updated_at"] or r["created_at"] or ""
        prev = scored.get(r["id"])
        if prev is None or rel > prev[0]:
            scored[r["id"]] = (rel, ts, int(r["_pm_rowid"]), r)

    ranked = sorted(scored.values(), key=lambda tup: (tup[0], tup[1], tup[2]), reverse=True)
    return [tup[3] for tup in ranked[:cap]]


def create_handoff(store, actor, data):
    setup(store)
    store.check_access(actor)
    allowed_fields = {
        "to_actor", "project", "scope", "goal", "gave", "withheld",
        "next_steps", "storage_scope", "thread_id", "branch", "commit_ref", "coordinator_actor", "key",
    }
    if data.keys() - allowed_fields:
        raise Fault(400, "交接请求包含未允许字段")
    to_actor = string(data, "to_actor", required=True, limit=64)
    if to_actor == actor:
        raise Fault(400, "交接发起方与接收方不能相同")
    sender_id = store._identity(actor)
    recipient_id = store.identities.get(to_actor)
    if not recipient_id:
        raise Fault(404, f"找不到接收成员：{to_actor}")
    coordinator_actor = string(data, "coordinator_actor", required=False, limit=64) or None
    coordinator_id = None
    if coordinator_actor:
        coordinator_id = store.identities.get(coordinator_actor)
        if not coordinator_id:
            raise Fault(404, f"找不到统筹协调成员：{coordinator_actor}")
    project = _validate_project(data)
    goal = _check_clean_text(string(data, "goal", required=True, limit=1000), "goal")
    branch = _check_clean_text(string(data, "branch", required=False, limit=120), "branch")
    commit_ref = _check_clean_text(string(data, "commit_ref", required=False, limit=64), "commit_ref")
    gave, gave_json = _validate_gave(data.get("gave"), allow_empty=False)
    withheld, withheld_json = _validate_withheld(data.get("withheld"))
    next_steps, next_steps_json = _validate_string_list(data.get("next_steps"), "next_steps", required=False)
    storage_scope = _validate_storage_scope(data.get("storage_scope"), default="task")
    req_key = _req_key(data, "key")

    shared_scopes = set(sender_id["scopes"]) & set(recipient_id["scopes"])
    scope = string(data, "scope", required=False, limit=64)
    if scope:
        if scope not in shared_scopes:
            raise Fault(403, "发起方与接收方缺少共同授权的项目范围")
    else:
        if not shared_scopes:
            raise Fault(403, "发起方与接收方没有共同授权的项目范围")
        scope = sorted(shared_scopes)[0]
    if coordinator_actor and scope not in coordinator_id.get("scopes", ()):
        raise Fault(403, f"统筹协调成员 {coordinator_actor} 不在范围 {scope} 的授权内")

    thread_id = string(data, "thread_id", required=False, limit=64)
    if thread_id:
        try:
            thread_id = canonical_id(thread_id)
        except Exception as exc:
            raise Fault(400, "thread_id 须为有效 UUID") from exc

    mirror_queue: list[tuple[str, str, bytes]] = []
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            store.require_grant(conn, actor, sender_id)
            store.require_grant(conn, to_actor, recipient_id)
            if coordinator_actor and coordinator_id:
                store.require_grant(conn, coordinator_actor, coordinator_id)
            existing = conn.execute(
                "SELECT * FROM structured_handoffs WHERE from_actor=? AND request_key=?",
                (actor, req_key),
            ).fetchone()
            if existing is not None:
                reqs = conn.execute(
                    "SELECT * FROM handoff_context_requests WHERE handoff_id=? ORDER BY created_at",
                    (existing["id"],),
                ).fetchall()
                conn.execute("COMMIT")
                return _row_to_handoff(existing, reqs)

            now = timestamp()
            if thread_id:
                row = conn.execute("SELECT scope FROM threads WHERE id=?", (thread_id,)).fetchone()
                if row is None:
                    raise Fault(404, "指定的关联原帖不存在")
                if row["scope"] != scope:
                    raise Fault(403, "关联原帖与交接范围不一致")
            else:
                thread_id = uid()
                title = f"[交接] {project}：{goal[:60]}"
                conn.execute(
                    "INSERT INTO threads(id,title,scope,actor,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                    (thread_id, title, scope, actor, now, now),
                )

            handoff_id = uid()
            conn.execute(
                """INSERT INTO structured_handoffs(
                    id,thread_id,scope,project,from_actor,to_actor,coordinator_actor,goal,branch,commit_ref,
                    gave_json,withheld_json,next_steps_json,storage_scope,status,archived,
                    request_key,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',0,?,?,?)""",
                (handoff_id, thread_id, scope, project, actor, to_actor, coordinator_actor, goal, branch, commit_ref,
                 gave_json, withheld_json, next_steps_json, storage_scope, req_key, now, now),
            )
            if storage_scope == "project":
                _insert_project_memory(
                    conn,
                    scope=scope,
                    project=project,
                    handoff_id=handoff_id,
                    author=actor,
                    items=gave,
                    now=now,
                    store=store,
                    thread_id=thread_id,
                    title_hint=goal[:120],
                    mirror_queue=mirror_queue,
                )
            audit = (
                f"发起结构化交接 [{project}] → {to_actor}：{goal}"
                f"（交付 {len(gave)} 项，扣留 {len(withheld)} 项，入库={storage_scope}）"
            )
            store._message(
                conn, thread_id, "chat", actor, audit, target=to_actor,
                details={"via": "structured-handoff", "handoff_id": handoff_id, "project": project,
                         "storage_scope": storage_scope, "gave_count": len(gave), "withheld_count": len(withheld)},
            )
            conn.execute("UPDATE threads SET updated_at=? WHERE id=?", (now, thread_id))
            row = conn.execute("SELECT * FROM structured_handoffs WHERE id=?", (handoff_id,)).fetchone()
            conn.execute("COMMIT")
            created = _row_to_handoff(row)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    _run_post_commit_mirrors(store, mirror_queue)
    try:
        _maybe_wake_structured_handoff(store, created)
    except Exception:
        pass
    return created


def _with_guidance(conn, store, actor, row, packet):
    # Guidance is a temporary owner-to-executor channel, not shared project memory.
    if actor in {store.owner_id, row["to_actor"]} and row["status"] in {"open", "taken"}:
        packet["guidance"] = [dict(note) for note in conn.execute(
            "SELECT id,kind,text,created_at,acknowledged_at FROM handoff_guidance "
            "WHERE handoff_id=? ORDER BY rowid", (row["id"],)
        )]
    return packet


def update_guidance(store, actor, handoff_id, data, *, note_id=None):
    """Record an explicit note or an execution-side receipt, never a task or a command."""
    setup(store)
    store.check_access(actor)
    try:
        handoff_id = canonical_id(handoff_id)
        if note_id is not None:
            note_id = canonical_id(note_id)
    except (TypeError, ValueError) as exc:
        raise Fault(400, "交接单或消息编号无效") from exc
    if note_id is None:
        if actor != store.owner_id:
            raise Fault(403, "仅机主可提交补充或纠偏")
        if set(data) != {"kind", "text", "key"} or data["kind"] not in ("context", "correction"):
            raise Fault(400, "请指定补充或纠偏及唯一请求编号")
        key = string(data, "key", limit=MAX_KEY_LEN)
        text = _check_clean_text(string(data, "text", limit=1000), "text")
        if any((ord(c) < 32 and c not in '\r\n\t') or 0xd800 <= ord(c) <= 0xdfff for c in text + key):
            raise Fault(400, "包含无效字符")
    elif set(data) != {"lease"}:
        raise Fault(400, "确认收到需要有效的领单租约")

    with closing(store._connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM structured_handoffs WHERE id=?", (handoff_id,)).fetchone()
        if row is None:
            raise Fault(404, "找不到交接单")
        store._scope(actor, row["scope"])
        if note_id is not None and actor != row["to_actor"]:
            raise Fault(403, "仅当前执行方可确认收到")
        if row["archived"] or row["status"] not in {"open", "taken"}:
            raise Fault(409, "交接已结束，请核对最新回执")
        now = timestamp()
        if note_id is None:
            previous = conn.execute(
                "SELECT id,kind,text FROM handoff_guidance WHERE handoff_id=? AND request_key=?",
                (handoff_id, key),
            ).fetchone()
            if previous:
                if previous["kind"] != data["kind"] or previous["text"] != text:
                    raise Fault(409, "请求编号已用于其他内容")
                note_id = previous["id"]
            else:
                count = conn.execute("SELECT COUNT(*) FROM handoff_guidance WHERE handoff_id=?",
                                     (handoff_id,)).fetchone()[0]
                if count >= 32:
                    raise Fault(409, "该交接单已有 32 条指引，请先与执行方核对")
                note_id = uid()
                conn.execute("INSERT INTO handoff_guidance(id,handoff_id,kind,text,request_key,created_at) "
                             "VALUES (?,?,?,?,?,?)", (note_id, handoff_id, data["kind"], text, key, now))
                # Keep a receipt, not the private guidance text, on the shared thread.
                action = "纠偏" if data["kind"] == "correction" else "补充信息"
                store._message(conn, row["thread_id"], "chat", actor,
                               f"机主已向执行方发送{action}，请在交接单内查收。",
                               target=row["to_actor"],
                               details={"via": "structured-handoff", "action": "guidance",
                                        "handoff_id": handoff_id})
                conn.execute("UPDATE structured_handoffs SET updated_at=? WHERE id=?", (now, handoff_id))
        else:
            lease = string(data, "lease", limit=160)
            if (row["status"] != "taken" or not row["lease"] or (row["lease_until"] or 0) <= time.time()
                    or not lease.isascii() or not secrets.compare_digest(lease, row["lease"])):
                raise Fault(409, "领单租约无效或已过期")
            changed = conn.execute("UPDATE handoff_guidance SET acknowledged_at=? "
                                   "WHERE id=? AND handoff_id=? AND acknowledged_at IS NULL",
                                   (now, note_id, handoff_id)).rowcount
            if changed:
                conn.execute("UPDATE structured_handoffs SET updated_at=? WHERE id=?", (now, handoff_id))
        note = conn.execute("SELECT id,handoff_id,kind,created_at,acknowledged_at FROM handoff_guidance "
                            "WHERE id=? AND handoff_id=?", (note_id, handoff_id)).fetchone()
        if note is None:
            raise Fault(404, "未找到该交接单的指引")
        result = dict(note, to_actor=row["to_actor"])
        conn.execute("COMMIT")
        return result


def list_handoffs(store, actor, query=""):
    setup(store)
    store.check_access(actor)
    params = parse_qs(query, keep_blank_values=False)
    role = (params.get("role") or ["all"])[0]
    if role not in {"inbox", "sent", "all"}:
        raise Fault(400, "role 参数须为 inbox、sent 或 all")
    include_archived = (params.get("include_archived") or ["0"])[0] in {"1", "true", "yes"}
    project_filter = (params.get("project") or [None])[0]
    scopes = sorted(set(store._identity(actor)["scopes"]))
    if not scopes:
        return {"actor": actor, "handoffs": [], "pending_context_requests": []}
    with closing(store._connect()) as conn:
        clauses = []
        args = []
        slots = ",".join("?" for _ in scopes)
        clauses.append(f"scope IN ({slots})")
        args.extend(scopes)
        if role == "inbox":
            clauses.append("to_actor=?")
            args.append(actor)
        elif role == "sent":
            clauses.append("from_actor=?")
            args.append(actor)
        elif actor != store.owner_id and not store._is_coordinator(actor):
            clauses.append("(from_actor=? OR to_actor=? OR coordinator_actor=?)")
            args.extend([actor, actor, actor])
        if not include_archived:
            clauses.append("archived=0")
        if project_filter:
            clauses.append("project=?")
            args.append(project_filter)
        where = " WHERE " + " AND ".join(clauses)
        rows = conn.execute(
            f"SELECT * FROM structured_handoffs{where} ORDER BY updated_at DESC LIMIT 100",
            args,
        ).fetchall()
        handoffs = []
        for r in rows:
            reqs = conn.execute(
                "SELECT * FROM handoff_context_requests WHERE handoff_id=? ORDER BY created_at",
                (r["id"],),
            ).fetchall()
            packet = _row_to_handoff(r, reqs, include_archived_payload=include_archived)
            handoffs.append(_with_guidance(conn, store, actor, r, packet))
        pending_ctx = conn.execute(
            "SELECT * FROM handoff_context_requests WHERE holder=? AND status='pending' ORDER BY created_at",
            (actor,),
        ).fetchall()
        return {
            "actor": actor,
            "handoffs": handoffs,
            "pending_context_requests": [_row_to_context_request(r) for r in pending_ctx],
        }


def get_handoff(store, actor, handoff_id):
    setup(store)
    store.check_access(actor)
    try:
        handoff_id = canonical_id(handoff_id)
    except Exception as exc:
        raise Fault(400, "handoff_id 格式无效") from exc
    with closing(store._connect()) as conn:
        row = conn.execute("SELECT * FROM structured_handoffs WHERE id=?", (handoff_id,)).fetchone()
        if row is None:
            raise Fault(404, "找不到该交接单")
        store._scope(actor, row["scope"])
        _require_participant(store, actor, row, conn=conn)
        reqs = conn.execute(
            "SELECT * FROM handoff_context_requests WHERE handoff_id=? ORDER BY created_at",
            (handoff_id,),
        ).fetchall()
        return _with_guidance(conn, store, actor, row, _row_to_handoff(row, reqs))


def take_handoff(store, actor, handoff_id, data):
    setup(store)
    store.check_access(actor)
    try:
        handoff_id = canonical_id(handoff_id)
    except Exception as exc:
        raise Fault(400, "handoff_id 格式无效") from exc
    if data.keys() - {"key"}:
        raise Fault(400, "take 参数仅允许 key")
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM structured_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if row is None:
                raise Fault(404, "找不到该交接单")
            store._scope(actor, row["scope"])
            if actor not in {row["to_actor"], store.owner_id}:
                raise Fault(403, "仅指定接收方或机主可领单")
            if row["status"] in FINISH_STATUSES or row["archived"]:
                raise Fault(409, f"该交接单已结束（{row['status']}），一次一用上下文已归档")
            now_epoch = time.time()
            now = timestamp(now_epoch)
            lease = row["lease"] if (row["status"] == "taken" and row["lease"] and (row["lease_until"] or 0) > now_epoch) else secrets.token_urlsafe(24)
            lease_until = now_epoch + DEFAULT_LEASE_SECONDS
            conn.execute(
                "UPDATE structured_handoffs SET status='taken',lease=?,lease_until=?,taken_at=COALESCE(taken_at,?),updated_at=? WHERE id=?",
                (lease, lease_until, now, now, handoff_id),
            )
            store._message(
                conn, row["thread_id"], "chat", actor,
                f"已领单接手 [{row['project']}]（交接单 {handoff_id[:8]}）",
                target=row["from_actor"],
                details={"via": "structured-handoff", "action": "take", "handoff_id": handoff_id},
            )
            updated = conn.execute("SELECT * FROM structured_handoffs WHERE id=?", (handoff_id,)).fetchone()
            reqs = conn.execute(
                "SELECT * FROM handoff_context_requests WHERE handoff_id=? ORDER BY created_at",
                (handoff_id,),
            ).fetchall()
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        result = _row_to_handoff(updated, reqs)
        result["lease"] = lease
        result["lease_until"] = timestamp(lease_until)
        return _with_guidance(conn, store, actor, updated, result)


def request_context(store, actor, handoff_id, data):
    setup(store)
    store.check_access(actor)
    try:
        handoff_id = canonical_id(handoff_id)
    except Exception as exc:
        raise Fault(400, "handoff_id 格式无效") from exc
    if data.keys() - {"need", "purpose", "key"}:
        raise Fault(400, "上下文索取请求仅允许 need、purpose、key")
    need, need_json = _validate_need(data.get("need"))
    purpose = _check_clean_text(string(data, "purpose", required=True, limit=600), "purpose")
    req_key = _req_key(data, "key")

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM structured_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if row is None:
                raise Fault(404, "找不到该交接单")
            store._scope(actor, row["scope"])
            if actor not in {row["to_actor"], store.owner_id}:
                raise Fault(403, "仅交接接收方或机主可发起按需索取")
            if row["status"] in FINISH_STATUSES or row["archived"]:
                raise Fault(409, "交接单已结束，不可继续索取上下文")
            existing = conn.execute(
                "SELECT * FROM handoff_context_requests WHERE handoff_id=? AND requester=? AND request_key=?",
                (handoff_id, actor, req_key),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return _row_to_context_request(existing)
            req_id = uid()
            now = timestamp()
            conn.execute(
                """INSERT INTO handoff_context_requests(
                    id,handoff_id,requester,holder,need_json,purpose,status,archived,request_key,created_at
                ) VALUES (?,?,?,?,?,?,'pending',0,?,?)""",
                (req_id, handoff_id, actor, row["from_actor"], need_json, purpose, req_key, now),
            )
            kinds = ", ".join(sorted({item["kind"] for item in need}))
            store._message(
                conn, row["thread_id"], "chat", actor,
                f"按需索取补充上下文 [{row['project']}]（类别：{kinds}；用途：{purpose}）",
                target=row["from_actor"],
                details={"via": "structured-handoff", "action": "request_context",
                         "handoff_id": handoff_id, "request_id": req_id},
            )
            conn.execute("UPDATE structured_handoffs SET updated_at=? WHERE id=?", (now, handoff_id))
            created = conn.execute("SELECT * FROM handoff_context_requests WHERE id=?", (req_id,)).fetchone()
            conn.execute("COMMIT")
            return _row_to_context_request(created)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def deliver_context(store, actor, handoff_id, req_id, data):
    setup(store)
    store.check_access(actor)
    try:
        handoff_id = canonical_id(handoff_id)
        req_id = canonical_id(req_id)
    except Exception as exc:
        raise Fault(400, "handoff_id 或 request_id 格式无效") from exc
    if data.keys() - {"decision", "gave", "withheld", "storage_scope", "key"}:
        raise Fault(400, "上下文交付包含未允许字段")
    decision = data.get("decision")
    if not isinstance(decision, str) or decision not in DECISIONS:
        raise Fault(400, "decision 须为 granted、partial 或 denied")
    gave, gave_json = _validate_gave(data.get("gave", []), allow_empty=(decision == "denied"))
    withheld, withheld_json = _validate_withheld(data.get("withheld"))
    if decision in {"partial", "denied"} and not withheld:
        raise Fault(400, "当 decision 为 partial 或 denied 时，必须在 withheld 中写明未提供项及原因")
    storage_scope = _validate_storage_scope(data.get("storage_scope"), default="task")
    deliver_key = _req_key(data, "key")

    mirror_queue: list[tuple[str, str, bytes]] = []
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            handoff = conn.execute("SELECT * FROM structured_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if handoff is None:
                raise Fault(404, "找不到该交接单")
            store._scope(actor, handoff["scope"])
            req = conn.execute(
                "SELECT * FROM handoff_context_requests WHERE id=? AND handoff_id=?",
                (req_id, handoff_id),
            ).fetchone()
            if req is None:
                raise Fault(404, "找不到对应的上下文索取请求")
            if actor not in {req["holder"], store.owner_id}:
                raise Fault(403, "持有方裁量：仅原持有方或机主可决定交付内容")
            if req["status"] != "pending":
                if req["deliver_key"] == deliver_key:
                    conn.execute("COMMIT")
                    return _row_to_context_request(req)
                raise Fault(409, f"该上下文索取请求已处理（{req['status']}）")
            if handoff["status"] in FINISH_STATUSES or handoff["archived"]:
                raise Fault(409, "交接单已结束，不能再交付补充上下文")

            now = timestamp()
            conn.execute(
                """UPDATE handoff_context_requests
                   SET status=?,gave_json=?,withheld_json=?,storage_scope=?,deliver_key=?,answered_at=?
                   WHERE id=?""",
                (decision, gave_json, withheld_json, storage_scope, deliver_key, now, req_id),
            )
            if storage_scope == "project" and gave:
                _insert_project_memory(
                    conn,
                    scope=handoff["scope"],
                    project=handoff["project"],
                    handoff_id=handoff_id,
                    author=actor,
                    items=gave,
                    now=now,
                    store=store,
                    thread_id=handoff["thread_id"],
                    title_hint=handoff["goal"][:120],
                    mirror_queue=mirror_queue,
                )
            store._message(
                conn, handoff["thread_id"], "chat", actor,
                f"持有方裁量答复 [{handoff['project']}]：{decision}（交付 {len(gave)} 项，扣留 {len(withheld)} 项，入库={storage_scope}）",
                target=req["requester"],
                details={"via": "structured-handoff", "action": "deliver_context",
                         "handoff_id": handoff_id, "request_id": req_id, "decision": decision},
            )
            conn.execute("UPDATE structured_handoffs SET updated_at=? WHERE id=?", (now, handoff_id))
            updated = conn.execute("SELECT * FROM handoff_context_requests WHERE id=?", (req_id,)).fetchone()
            conn.execute("COMMIT")
            result = _row_to_context_request(updated)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    _run_post_commit_mirrors(store, mirror_queue)
    return result


def finish_handoff(store, actor, handoff_id, data):
    setup(store)
    store.check_access(actor)
    try:
        handoff_id = canonical_id(handoff_id)
    except Exception as exc:
        raise Fault(400, "handoff_id 格式无效") from exc
    allowed = {"status", "summary", "verification", "next_steps", "artifacts", "promote_to_project", "lease", "key"}
    if data.keys() - allowed:
        raise Fault(400, "结单回执包含未允许字段")
    status = data.get("status", "completed")
    if not isinstance(status, str) or status not in FINISH_STATUSES:
        raise Fault(400, f"status 须属于 {sorted(FINISH_STATUSES)}")
    summary = _check_clean_text(string(data, "summary", required=True, limit=2500), "summary")
    verification = _check_clean_text(string(data, "verification", required=False, limit=1500), "verification")
    next_steps, _ = _validate_string_list(data.get("next_steps"), "next_steps", required=False)
    artifacts, _ = _validate_string_list(data.get("artifacts"), "artifacts", required=False)
    promote = data.get("promote_to_project")
    promoted_items = []
    if promote is not None:
        promoted_items, _ = _validate_gave(promote, allow_empty=True)

    mirror_queue: list[tuple[str, str, bytes]] = []
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM structured_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if row is None:
                raise Fault(404, "找不到该交接单")
            store._scope(actor, row["scope"])
            if status == "cancelled":
                if actor not in {row["from_actor"], store.owner_id}:
                    raise Fault(403, "仅发起方或机主可取消交接单")
            elif actor not in {row["to_actor"], store.owner_id}:
                raise Fault(403, "仅指定接收方或机主可提交交接回执")
            if row["status"] in FINISH_STATUSES:
                reqs = conn.execute(
                    "SELECT * FROM handoff_context_requests WHERE handoff_id=? ORDER BY created_at",
                    (handoff_id,),
                ).fetchall()
                conn.execute("COMMIT")
                return _row_to_handoff(row, reqs)
            if row["status"] == "taken" and row["lease"] and data.get("lease") and data["lease"] != row["lease"]:
                raise Fault(409, "提交回执所带 lease 与当前领单租约不一致")

            # Check under the same write lock as close, including a correction that raced the last read.
            pending = conn.execute(
                "SELECT COUNT(*) FROM handoff_guidance WHERE handoff_id=? "
                "AND kind='correction' AND acknowledged_at IS NULL", (handoff_id,),
            ).fetchone()[0]
            if pending and actor != store.owner_id and status == "completed":
                raise Fault(409, "有未确认的纠偏，请先 handoff_read 并用 handoff_ack_guidance 确认收悉")

            now = timestamp()
            receipt = {
                "unacknowledged_corrections": pending,
                "actor": actor,
                "status": status,
                "summary": summary,
                "verification": verification,
                "next_steps": next_steps,
                "artifacts": artifacts,
                "promoted_count": len(promoted_items),
                "at": now,
            }
            # Rule 4 (一次一用): task-scoped handoff packets & task-scoped context deliveries archive on finish!
            conn.execute("DELETE FROM handoff_guidance WHERE handoff_id=?", (handoff_id,))
            archive_handoff = 1 if row["storage_scope"] == "task" else 0
            conn.execute(
                """UPDATE structured_handoffs
                   SET status=?,receipt_json=?,lease=NULL,lease_until=NULL,archived=?,finished_at=?,updated_at=?
                   WHERE id=?""",
                (status, as_json(receipt), archive_handoff, now, now, handoff_id),
            )
            conn.execute(
                """UPDATE handoff_context_requests
                   SET archived=CASE WHEN storage_scope='project' THEN 0 ELSE 1 END,
                       status=CASE WHEN status='pending' THEN 'archived' ELSE status END
                   WHERE handoff_id=?""",
                (handoff_id,),
            )
            if promoted_items:
                _insert_project_memory(
                    conn,
                    scope=row["scope"],
                    project=row["project"],
                    handoff_id=handoff_id,
                    author=actor,
                    items=promoted_items,
                    now=now,
                    store=store,
                    thread_id=row["thread_id"],
                    title_hint=row["goal"][:120],
                    mirror_queue=mirror_queue,
                )
            store._message(
                conn, row["thread_id"], "chat", actor,
                f"交接单回执 [{row['project']}]（{status}）：{summary}"
                + (f"｜核验：{verification}" if verification else ""),
                target=row["from_actor"],
                details={"via": "structured-handoff", "action": "finish", "handoff_id": handoff_id,
                         "status": status, "archived_task_context": bool(archive_handoff)},
            )
            conn.execute("UPDATE threads SET updated_at=? WHERE id=?", (now, row["thread_id"]))
            updated = conn.execute("SELECT * FROM structured_handoffs WHERE id=?", (handoff_id,)).fetchone()
            reqs = conn.execute(
                "SELECT * FROM handoff_context_requests WHERE handoff_id=? ORDER BY created_at",
                (handoff_id,),
            ).fetchall()
            conn.execute("COMMIT")
            result = _row_to_handoff(updated, reqs)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    _run_post_commit_mirrors(store, mirror_queue)
    return result


def list_project_memory(store, actor, query="", *, include_all: bool = False):
    setup(store)
    store.check_access(actor)
    params = parse_qs(query, keep_blank_values=False)
    project = (params.get("project") or [None])[0]
    scope = (params.get("scope") or [None])[0]
    search_q = (params.get("q") or params.get("query") or [""])[0]
    status = (params.get("status") or ["active"])[0]
    inc_all_raw = (params.get("include_all") or [""])[0].strip().lower()
    effective_include_all = bool(include_all) or inc_all_raw in {"1", "true", "yes"}
    limit_raw = (params.get("limit") or ["200"])[0]
    try:
        limit = max(1, min(200, int(limit_raw)))
    except ValueError:
        limit = 200
    scopes = sorted(set(store._identity(actor)["scopes"]))
    if scope and scope not in scopes:
        raise Fault(403, "无此项目范围权限")
    if not scopes:
        return {"actor": actor, "items": []}
    with closing(store._connect()) as conn:
        rows = search_project_memory_rows(
            conn,
            scopes=scopes,
            project=project,
            scope=scope,
            query=search_q,
            status=status,
            include_all=effective_include_all,
            limit=limit,
        )
        items = [_row_to_project_memory(r) for r in rows]
        return {"actor": actor, "items": items}


def handle(server, actor, method, path, data, query=""):
    if server.worker_only:
        raise Fault(403, "结构化交接接口仅面向已认证本机或成员端点")
    store = server.store
    if path == "/api/project-memory":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询项目库")
        return list_project_memory(store, actor, query)
    parts = [p for p in path.strip("/").split("/") if p]
    # parts starts with ["api", "handoffs", ...]
    if parts == ["api", "handoffs"]:
        if method == "GET":
            return list_handoffs(store, actor, query)
        if method == "POST":
            return create_handoff(store, actor, data)
        raise Fault(405, "不支持的请求方法")
    if len(parts) == 3 and method == "GET":
        return get_handoff(store, actor, parts[2])
    if len(parts) == 4 and method == "POST":
        if parts[3] == "guidance":
            return update_guidance(store, actor, parts[2], data)
        if parts[3] == "take":
            return take_handoff(store, actor, parts[2], data)
        if parts[3] == "context-requests":
            return request_context(store, actor, parts[2], data)
        if parts[3] == "finish":
            return finish_handoff(store, actor, parts[2], data)
    if len(parts) == 6 and method == "POST" and parts[3] == "guidance" and parts[5] == "ack":
        return update_guidance(store, actor, parts[2], data, note_id=parts[4])
    if len(parts) == 6 and method == "POST" and parts[3] == "context-requests" and parts[5] == "deliver":
        return deliver_context(store, actor, parts[2], parts[4], data)
    raise Fault(404, "找不到该交接接口路径")
