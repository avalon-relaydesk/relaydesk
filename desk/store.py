"""Transactional, scope-checked relay. Each call owns its SQLite connection."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import inspect
import json
import math
from pathlib import Path
import secrets
import sqlite3
import threading
import time
import uuid

from .owner import owner_id
from .public_text import PRIVATE_MATERIAL
from .sqlite_compat import configure_connection


ACTIONS = {"inspect", "plan", "permission", "release", "irreversible", "product"}
READONLY_ACTIONS = {"inspect", "plan"}
ACTIVE = {"accepted", "running"}
CANCELLABLE = {"queued", "accepted", "running", "clarification", "decision", "waiting_peer"}
TERMINAL = {"succeeded", "failed", "cancelled", "revoked", "revoked_in_flight"}
EVENTS = {"running", "clarification", "decision", "succeeded", "failed"}
ACCEPTANCE_DECISIONS = {"verified", "disputed"}
PRIVATE = {"clarification", "clarified"}
BOUND_REPORT_FIELDS = {
    "project", "session", "session_mode", "adapter", "conclusion", "verification", "blockers",
    "artifact", "artifact_name", "artifact_body",
}
RECEIPT_PROOF_FIELDS = {"device_signature", "device_public_key", "external_anchor"}
ACTION_LABELS = {
    "inspect": "只读检查", "plan": "方案规划", "permission": "权限调整", "release": "生产发布",
    "irreversible": "不可逆变更", "product": "产品取舍",
}


class Fault(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def uid():
    return str(uuid.uuid4())


def timestamp(epoch=None):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, timezone.utc).isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")


def string(data, field, *, required=True, limit=8000):
    value = data.get(field, "")
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise Fault(400, f"字段 {field} 为空、格式错误或过长")
    return value.strip()


def as_json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError) as exc:
        raise Fault(400, "请求包含无效 JSON 值") from exc


def link_visibility(match):
    """Scope filters alone do not grant access to bilateral messages and their task history."""
    return (f" AND NOT EXISTS (SELECT 1 FROM peer_link_items pi JOIN peer_links pl ON pl.id=pi.link "
            f"WHERE ({match}) AND ? NOT IN (pl.first,pl.second,?)) ")


MESSAGE_ACCESS = link_visibility("pi.id=m.id OR pi.task=m.task_id")
TASK_ACCESS = link_visibility("pi.task=t.id")


def credential_revision(actor, identity):
    # A UI concurrency token, independent of the bearer and its stored verifier.
    if identity.get("lan_revision"):
        return identity["lan_revision"]
    if identity.get("token_hash"):
        return hashlib.sha256(("relaydesk-card-v1/" + actor + "/" + identity["token_hash"]).encode()).hexdigest()
    return None


def is_archived(identity):
    """Return True when an actor identity has been archived out of active rosters."""
    return bool(isinstance(identity, dict) and identity.get("archived"))


def active_identities(identities):
    """Return a shallow mapping excluding archived identities."""
    return {actor: info for actor, info in identities.items() if not is_archived(info)}


INVITATION_SCHEMA = """CREATE TABLE IF NOT EXISTS persona_invitations (
    owner TEXT NOT NULL, request_key TEXT NOT NULL, actor TEXT NOT NULL,
    thread TEXT NOT NULL REFERENCES threads(id), question TEXT NOT NULL, task TEXT NOT NULL UNIQUE,
    admission TEXT NOT NULL UNIQUE, issued_at REAL NOT NULL, binding_selection TEXT NOT NULL DEFAULT '{}',
    replaces TEXT, PRIMARY KEY(owner,request_key)
);
"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, scope TEXT NOT NULL,
    actor TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id), actor TEXT NOT NULL,
    target TEXT NOT NULL, goal TEXT NOT NULL, hint TEXT NOT NULL, context TEXT NOT NULL,
    acceptance TEXT NOT NULL, action TEXT NOT NULL, version TEXT NOT NULL, depth INTEGER NOT NULL,
    parent_id TEXT, status TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
    enqueued_at TEXT NOT NULL, claimed_at TEXT, started_at TEXT, finished_at TEXT,
    lease TEXT, lease_end REAL, recovery_required INTEGER NOT NULL DEFAULT 0,
    acceptor_id TEXT, acceptance_status TEXT, accepted_by TEXT, accepted_at TEXT, acceptance_note TEXT
);
CREATE TABLE IF NOT EXISTS verifiable_receipts (
    ledger_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
    thread_id TEXT NOT NULL REFERENCES threads(id),
    mandate_id TEXT,
    message_id TEXT REFERENCES messages(id),
    actor TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    answer_sha256 TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    proof_tier TEXT NOT NULL,
    device_public_key TEXT,
    device_signature TEXT,
    relay_public_key TEXT,
    relay_signature TEXT,
    external_anchor TEXT
);
CREATE INDEX IF NOT EXISTS verifiable_receipts_thread ON verifiable_receipts(thread_id);
CREATE INDEX IF NOT EXISTS verifiable_receipts_mandate ON verifiable_receipts(mandate_id);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id), task_id TEXT REFERENCES tasks(id),
    parent_id TEXT REFERENCES messages(id), actor TEXT NOT NULL, target TEXT, kind TEXT NOT NULL,
    text TEXT NOT NULL, at TEXT NOT NULL, details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message_ingress (
    message_id TEXT PRIMARY KEY REFERENCES messages(id), ingress TEXT NOT NULL
        CHECK (ingress IN ('relay-self', 'lan-peer'))
);
CREATE TABLE IF NOT EXISTS receipts (
    actor TEXT NOT NULL, key TEXT NOT NULL, path TEXT NOT NULL, payload TEXT NOT NULL,
    result TEXT NOT NULL, PRIMARY KEY(actor, key)
);
CREATE TABLE IF NOT EXISTS worker_owners (
    actor TEXT PRIMARY KEY, instance TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS persona_revocations (
    actor TEXT NOT NULL, revision TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY(actor,revision)
);
CREATE INDEX IF NOT EXISTS inbox ON tasks(target, status, enqueued_at);
CREATE INDEX IF NOT EXISTS task_thread ON tasks(thread_id);
CREATE INDEX IF NOT EXISTS message_thread ON messages(thread_id);
CREATE INDEX IF NOT EXISTS message_task ON messages(task_id);
CREATE TABLE IF NOT EXISTS discussion_steps (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id), root_id TEXT NOT NULL REFERENCES tasks(id),
    stage TEXT NOT NULL, question TEXT NOT NULL DEFAULT '', answer TEXT NOT NULL DEFAULT '',
    UNIQUE(root_id, stage)
);
CREATE TABLE IF NOT EXISTS discussion_policy (
    root_id TEXT PRIMARY KEY REFERENCES tasks(id), max_followups INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS discussion_rounds (
    root_id TEXT NOT NULL REFERENCES discussion_policy(root_id), number INTEGER NOT NULL,
    answer_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id), reply_id TEXT REFERENCES messages(id),
    PRIMARY KEY(root_id, number)
);
CREATE TABLE IF NOT EXISTS web_sessions (
    session_hash TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    secure INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS web_sessions_actor ON web_sessions(actor);
CREATE INDEX IF NOT EXISTS web_sessions_expires ON web_sessions(expires_at);
CREATE INDEX IF NOT EXISTS web_sessions_actor_seen ON web_sessions(actor, last_seen_at DESC);
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS seq_counters (
    name TEXT PRIMARY KEY,
    val INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO seq_counters(name, val) VALUES ('tasks', 0);
CREATE INDEX IF NOT EXISTS threads_scope_updated ON threads(scope, updated_at DESC);
CREATE INDEX IF NOT EXISTS tasks_target_status_lease ON tasks(target, status, lease_end);
CREATE INDEX IF NOT EXISTS messages_task_at ON messages(task_id, at DESC);
CREATE INDEX IF NOT EXISTS messages_task_kind_actor ON messages(task_id, kind, actor);
"""

_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: dict[tuple[str, int, int, int], tuple[int, int]] = {}
_WAVE_A_SCHEMA_VERSION = 3501
_STORE_SCHEMA_VERSION = 3601


def _db_identity_key(db_path) -> tuple[str, int, int, int] | None:
    raw = str(db_path)
    if raw == ":memory:" or raw.startswith("file::memory:"):
        return None
    try:
        resolved = Path(db_path).resolve()
        st = resolved.stat()
        if st.st_size <= 0:
            return None
        return (str(resolved), int(st.st_dev), int(st.st_ino), int(st.st_ctime_ns))
    except OSError:
        return None


def _read_db_versions(conn: sqlite3.Connection) -> tuple[int, int]:
    sv_row = conn.execute("PRAGMA schema_version").fetchone()
    uv_row = conn.execute("PRAGMA user_version").fetchone()
    return (int(sv_row[0]) if sv_row else 0, int(uv_row[0]) if uv_row else 0)


def _has_required_schema_markers(conn: sqlite3.Connection) -> bool:
    try:
        invite_cols = {r[1] for r in conn.execute("PRAGMA table_info(persona_invitations)")}
        mandate_cols = {r[1] for r in conn.execute("PRAGMA table_info(relay_mandates)")}
        task_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        session_cols = {r[1] for r in conn.execute("PRAGMA table_info(web_sessions)")}
        if "replaces" not in invite_cols:
            return False
        if not {
            "signature_version",
            "acceptor_id",
            "acceptance_status",
            "accepted_by",
            "accepted_at",
            "acceptance_note",
        }.issubset(mandate_cols):
            return False
        if not {
            "seq",
            "acceptor_id",
            "acceptance_status",
            "accepted_by",
            "accepted_at",
            "acceptance_note",
        }.issubset(task_cols):
            return False
        if "secure" not in session_cols:
            return False
        idx_names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name IN ('tasks_status_accept_fin', 'invite_actor', 'tasks_seq_idx')"
            ).fetchall()
        }
        if len(idx_names) < 3:
            return False
        from . import discussion_v36
        if not discussion_v36.has_schema_markers(conn):
            return False
        mig_row = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?",
            (_STORE_SCHEMA_VERSION,),
        ).fetchone()
        return mig_row is not None
    except sqlite3.Error:
        return False


def _probe_schema_current(
    db_path,
    cache_key: tuple[str, int, int, int],
    cached: tuple[int, int],
    *,
    locked: bool = False,
) -> bool:
    try:
        with closing(sqlite3.connect(db_path, isolation_level=None, timeout=10)) as probe:
            probe.execute("PRAGMA query_only=ON")
            cur_sv, cur_uv = _read_db_versions(probe)
            if (cur_sv, cur_uv) == cached and cur_uv >= _STORE_SCHEMA_VERSION:
                return True
            if cur_uv >= _STORE_SCHEMA_VERSION and _has_required_schema_markers(probe):
                if locked:
                    _INITIALIZED_DBS[cache_key] = (cur_sv, cur_uv)
                else:
                    with _INIT_LOCK:
                        _INITIALIZED_DBS[cache_key] = (cur_sv, cur_uv)
                return True
    except sqlite3.Error:
        return False
    return False


def _record_migration(conn: sqlite3.Connection, version: int, name: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
        (int(version), str(name), timestamp()),
    )


class Store:
    COORDINATOR_MAX_TASKS = 64

    def __init__(
        self,
        db_path,
        identities,
        lease_seconds=30,
        max_depth=3,
        max_tasks=24,
        state_dir=None,
        coordinator_max_tasks=COORDINATOR_MAX_TASKS,
    ):
        self.db_path = db_path
        self.state_dir = (
            Path(state_dir)
            if state_dir is not None
            else (Path(db_path).parent if str(db_path) != ":memory:" else None)
        )
        self.identities = identities
        self.owner_id = owner_id(identities)
        if (
            not math.isfinite(lease_seconds)
            or lease_seconds <= 0
            or max_depth < 1
            or max_tasks < 1
            or coordinator_max_tasks < 1
        ):
            raise ValueError("lease_seconds, max_depth and max_tasks must be positive")
        self.lease_seconds = lease_seconds
        self.max_depth = max_depth
        self.max_tasks = max_tasks
        self.coordinator_max_tasks = max(max_tasks, coordinator_max_tasks)
        self.event_bus = None
        self._sync_hook = None
        self._sync_hook_lock = threading.Lock()
        self._tx_local = threading.local()
        self._ensure_initialized()

    def set_sync_hook(self, cb):
        """Register (or clear with None) a post-commit hook for Local-First sync_op_log capture."""
        if cb is not None and not callable(cb):
            raise TypeError("sync hook must be callable or None")
        with self._sync_hook_lock:
            self._sync_hook = cb

    def _queue_sync_op(self, op: dict) -> None:
        ops = getattr(self._tx_local, "sync_ops", None)
        if isinstance(ops, list):
            ops.append(op)
            return
        # Direct internal call outside handle(): dispatch immediately on best-effort basis.
        self._dispatch_sync_ops([op])

    def _emit_pending_events(self, events: list[tuple[str, dict, list[str]]]) -> None:
        if not events:
            return
        bus = getattr(self, "event_bus", None)
        try:
            from . import event_bus as default_event_bus
        except ImportError:
            default_event_bus = None
        for ev_type, payload, actors in events:
            if bus is not None:
                bus.publish(ev_type, payload, actors=actors)
            elif default_event_bus is not None:
                default_event_bus.publish(ev_type, payload, actors=actors)

    def _dispatch_sync_ops(self, ops: list[dict]) -> None:
        if not ops:
            return
        with self._sync_hook_lock:
            cb = self._sync_hook
        if cb is None:
            return
        accepts_kwargs = False
        try:
            sig = inspect.signature(cb)
            params = sig.parameters
            accepts_kwargs = "entity_type" in params and "entity_id" in params and "op_kind" in params
        except (TypeError, ValueError):
            accepts_kwargs = False
        for op in ops:
            try:
                if accepts_kwargs:
                    cb(
                        entity_type=op["entity_type"],
                        entity_id=op["entity_id"],
                        op_kind=op["op_kind"],
                        payload=op["payload"],
                        scope=op.get("scope", "owner_full"),
                        room_id=op.get("room_id", ""),
                    )
                else:
                    cb(op)
            except Exception:
                # Sync hooks must never abort or corrupt the committed SQLite transaction.
                pass

    def _default_sync_scope(self) -> str:
        owner_ident = self.identities.get(self.owner_id) or {}
        scopes = owner_ident.get("scopes") or ()
        if scopes and isinstance(scopes[0], str) and scopes[0].strip():
            return scopes[0].strip()
        return "demo"

    def apply_synced_thread(self, payload: dict, origin_node_id: str) -> dict:
        """Idempotently replay a remote synced thread into central.sqlite without triggering sync_hook."""
        if not isinstance(payload, dict):
            return {"ok": False, "applied": False, "duplicate": False, "reason": "invalid_payload"}
        thread_id = str(payload.get("thread_id") or payload.get("id") or "").strip()
        if not thread_id or len(thread_id) > 128:
            return {"ok": False, "applied": False, "duplicate": False, "reason": "missing_thread_id"}
        origin = str(origin_node_id or "").strip()
        now = timestamp()
        title = str(payload.get("title") or "跨机同步讨论").strip()[:240] or "跨机同步讨论"
        scope = str(payload.get("scope") or self._default_sync_scope()).strip()[:128] or self._default_sync_scope()
        actor = str(payload.get("actor") or self.owner_id or "owner").strip()[:128] or "owner"
        created_at = str(payload.get("created_at") or now).strip()[:64] or now
        updated_at = str(payload.get("updated_at") or created_at).strip()[:64] or created_at

        created = False
        applied = False
        duplicate = False
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id, title, scope, actor, created_at, updated_at FROM threads WHERE id=?",
                (thread_id,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO threads(id, title, scope, actor, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (thread_id, title, scope, actor, created_at, updated_at),
                )
                created = True
                applied = True
            else:
                cur_updated = str(existing["updated_at"] or "")
                cur_title = str(existing["title"] or "")
                explicit_updated = bool(str(payload.get("updated_at") or "").strip())
                title_changed = bool(title and title != cur_title)
                if title_changed and (
                    updated_at > cur_updated
                    or (updated_at >= cur_updated and cur_title == "跨机同步讨论")
                ):
                    conn.execute(
                        "UPDATE threads SET title=?, updated_at=? WHERE id=?",
                        (title, max(cur_updated, updated_at), thread_id),
                    )
                    applied = True
                elif explicit_updated and updated_at > cur_updated:
                    conn.execute(
                        "UPDATE threads SET updated_at=? WHERE id=?",
                        (updated_at, thread_id),
                    )
                    applied = True
                else:
                    duplicate = True

        if applied and self.event_bus is not None:
            try:
                actors = {self.owner_id, actor}
                actors.discard(None)
                actors.discard("")
                self.event_bus.publish(
                    "thread.created" if created else "thread.updated",
                    {
                        "thread_id": thread_id,
                        "scope": scope,
                        "actor": actor,
                        "origin_node_id": origin,
                        "from_sync": True,
                    },
                    actors=actors,
                )
            except Exception:
                pass

        return {
            "ok": True,
            "applied": applied,
            "created": created,
            "duplicate": duplicate,
            "thread_id": thread_id,
            "origin_node_id": origin,
        }

    def apply_synced_message(self, payload: dict, origin_node_id: str) -> dict:
        """Idempotently replay a remote synced message into central.sqlite without triggering sync_hook."""
        if not isinstance(payload, dict):
            return {"ok": False, "applied": False, "duplicate": False, "reason": "invalid_payload"}
        message_id = str(payload.get("message_id") or payload.get("id") or "").strip()
        thread_id = str(payload.get("thread_id") or "").strip()
        if not message_id or not thread_id or len(message_id) > 128 or len(thread_id) > 128:
            return {"ok": False, "applied": False, "duplicate": False, "reason": "missing_ids"}
        origin = str(origin_node_id or "").strip()
        now = timestamp()
        kind = str(payload.get("kind") or "chat").strip()[:32] or "chat"
        actor = str(payload.get("actor") or self.owner_id or "owner").strip()[:128] or "owner"
        raw_target = payload.get("target")
        target = str(raw_target).strip()[:128] if isinstance(raw_target, str) and raw_target.strip() else None
        raw_text = payload.get("text") if "text" in payload else payload.get("body")
        text = str(raw_text or "")[:8000]
        at = str(payload.get("at") or payload.get("created_at") or now).strip()[:64] or now
        raw_details = payload.get("details")
        details = dict(raw_details) if isinstance(raw_details, dict) else {}
        if origin:
            details["origin_node_id"] = origin
            details.setdefault("source_node", origin)
        details["from_sync"] = True
        raw_task_id = payload.get("task_id")
        req_task_id = str(raw_task_id).strip()[:128] if isinstance(raw_task_id, str) and raw_task_id.strip() else None
        raw_parent_id = payload.get("parent_id")
        req_parent_id = str(raw_parent_id).strip()[:128] if isinstance(raw_parent_id, str) and raw_parent_id.strip() else None
        scope = str(payload.get("scope") or self._default_sync_scope()).strip()[:128] or self._default_sync_scope()
        thread_title = str(payload.get("thread_title") or "跨机同步讨论").strip()[:240] or "跨机同步讨论"

        applied = False
        duplicate = False
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            exists = conn.execute("SELECT 1 FROM messages WHERE id=?", (message_id,)).fetchone()
            if exists is not None:
                duplicate = True
            else:
                trow = conn.execute("SELECT id, updated_at FROM threads WHERE id=?", (thread_id,)).fetchone()
                if trow is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO threads(id, title, scope, actor, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (thread_id, thread_title, scope, actor, at, at),
                    )
                eff_task_id = None
                if req_task_id:
                    if conn.execute("SELECT 1 FROM tasks WHERE id=?", (req_task_id,)).fetchone() is not None:
                        eff_task_id = req_task_id
                    else:
                        details["synced_task_id"] = req_task_id
                eff_parent_id = None
                if req_parent_id:
                    if conn.execute("SELECT 1 FROM messages WHERE id=?", (req_parent_id,)).fetchone() is not None:
                        eff_parent_id = req_parent_id
                    else:
                        details["synced_parent_id"] = req_parent_id
                actor_node_id = str(payload.get("actor_node_id") or origin or "").strip().lower()[:128]
                turn_chain_id = str(payload.get("turn_chain_id") or "").strip()[:128]
                raw_hop = payload.get("hop_count", 0)
                hop_count = raw_hop if type(raw_hop) is int and raw_hop >= 0 else 0
                conn.execute(
                    "INSERT OR IGNORE INTO messages("
                    "id, thread_id, task_id, parent_id, actor, target, kind, text, at, details, "
                    "actor_node_id, turn_chain_id, hop_count"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        message_id, thread_id, eff_task_id, eff_parent_id, actor, target, kind, text, at,
                        as_json(details), actor_node_id, turn_chain_id, hop_count,
                    ),
                )
                conn.execute(
                    "UPDATE threads SET updated_at = CASE WHEN updated_at < ? THEN ? ELSE updated_at END WHERE id=?",
                    (at, at, thread_id),
                )
                applied = True

        if applied and self.event_bus is not None:
            try:
                actors = {self.owner_id, actor, target}
                actors.discard(None)
                actors.discard("")
                local_ident = self.identities.get(actor) if not origin else None
                self.event_bus.publish(
                    "message.created",
                    {
                        "thread_id": thread_id,
                        "message_id": message_id,
                        "actor": actor,
                        **({"actor_name": local_ident["name"]} if isinstance(local_ident, dict) and local_ident.get("name") else {}),
                        **({"canonical_id": f"{actor}@{origin}"} if origin else {}),
                        "target": target,
                        "kind": kind,
                        "origin_node_id": origin,
                        "from_sync": True,
                    },
                    actors=actors,
                )
            except Exception:
                pass

        return {
            "ok": True,
            "applied": applied,
            "duplicate": duplicate,
            "message_id": message_id,
            "thread_id": thread_id,
            "origin_node_id": origin,
        }

    def _ensure_initialized(self):
        cache_key = _db_identity_key(self.db_path)
        if cache_key is not None:
            with _INIT_LOCK:
                cached = _INITIALIZED_DBS.get(cache_key)
            if cached is not None and _probe_schema_current(self.db_path, cache_key, cached):
                return
        with _INIT_LOCK:
            cache_key = _db_identity_key(self.db_path)
            if cache_key is not None:
                cached = _INITIALIZED_DBS.get(cache_key)
                if cached is not None and _probe_schema_current(self.db_path, cache_key, cached, locked=True):
                    return
            with closing(self._connect()) as conn:
                configure_connection(conn, self.db_path, timeout_ms=10000, set_journal=True)
                from .mandate import SCHEMA as mandate_schema
                from .peer_links import SCHEMA as link_schema
                try:
                    from .member_registry import SCHEMA as member_schema
                except ImportError:
                    member_schema = ""
                conn.executescript(SCHEMA + mandate_schema + INVITATION_SCHEMA + link_schema + member_schema)
                acceptance_cols = (
                    ("acceptor_id", "TEXT"),
                    ("acceptance_status", "TEXT"),
                    ("accepted_by", "TEXT"),
                    ("accepted_at", "TEXT"),
                    ("acceptance_note", "TEXT"),
                )
                invite_cols = {r[1] for r in conn.execute("PRAGMA table_info(persona_invitations)")}
                mandate_cols = {r[1] for r in conn.execute("PRAGMA table_info(relay_mandates)")}
                task_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
                session_cols = {r[1] for r in conn.execute("PRAGMA table_info(web_sessions)")}
                need_invite_rebuild = "replaces" not in invite_cols
                need_mandate_cols = [
                    *((("signature_version", "INTEGER NOT NULL DEFAULT 1"),) if "signature_version" not in mandate_cols else ()),
                    *((col, typ) for col, typ in acceptance_cols if col not in mandate_cols),
                ]
                need_task_cols = [
                    *((col, typ) for col, typ in acceptance_cols if col not in task_cols),
                    *((("seq", "INTEGER"),) if "seq" not in task_cols else ()),
                ]
                need_session_secure = "secure" not in session_cols

                # Rebuild persona_invitations safely outside FK=ON per SQLite 12-step schema migration procedure.
                if need_invite_rebuild:
                    conn.execute("PRAGMA foreign_keys=OFF")
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            columns = {r[1] for r in conn.execute("PRAGMA table_info(persona_invitations)")}
                            if "replaces" not in columns:
                                conn.execute("ALTER TABLE persona_invitations RENAME TO original_persona_invites")
                                conn.execute(INVITATION_SCHEMA)
                                fields = "owner,request_key,actor,thread,question,task,admission,issued_at"
                                if "binding_selection" in columns:
                                    fields += ",binding_selection"
                                conn.execute(
                                    f"INSERT INTO persona_invitations({fields}) SELECT {fields} FROM original_persona_invites"
                                )
                                conn.execute("DROP TABLE original_persona_invites")
                            _record_migration(conn, 1, "persona_invitations_replaces")
                            conn.execute("COMMIT")
                        except BaseException:
                            if conn.in_transaction:
                                conn.execute("ROLLBACK")
                            raise
                        fk_issues = conn.execute("PRAGMA foreign_key_check(persona_invitations)").fetchall()
                        if fk_issues:
                            raise sqlite3.IntegrityError("persona_invitations foreign_key_check failed")
                    finally:
                        conn.execute("PRAGMA foreign_keys=ON")

                if need_mandate_cols or need_task_cols or need_session_secure:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        mandate_now = {r[1] for r in conn.execute("PRAGMA table_info(relay_mandates)")}
                        for col, typ in need_mandate_cols:
                            if col not in mandate_now:
                                conn.execute(f"ALTER TABLE relay_mandates ADD COLUMN {col} {typ}")
                        task_now = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
                        for col, typ in need_task_cols:
                            if col not in task_now:
                                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {typ}")
                        session_now = {r[1] for r in conn.execute("PRAGMA table_info(web_sessions)")}
                        if "secure" not in session_now:
                            conn.execute("ALTER TABLE web_sessions ADD COLUMN secure INTEGER NOT NULL DEFAULT 0")
                        _record_migration(conn, 2, "acceptance_task_seq_and_session_secure")
                        conn.execute("COMMIT")
                    except BaseException:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        raise

                # Create indexes dependent on migrated columns AFTER ALTER TABLE / rebuild migrations complete.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS tasks_status_accept_fin "
                    "ON tasks(status, acceptance_status, finished_at DESC)"
                )
                conn.execute("CREATE INDEX IF NOT EXISTS invite_actor ON persona_invitations(actor)")
                conn.execute("CREATE INDEX IF NOT EXISTS tasks_seq_idx ON tasks(seq)")

                # Ensure explicit monotonic task sequence values, trigger, and indexes exist idempotently.
                applied_versions = {
                    int(r[0]) for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
                }
                if _WAVE_A_SCHEMA_VERSION not in applied_versions:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        conn.execute("UPDATE tasks SET seq = rowid WHERE seq IS NULL")
                        conn.execute(
                            "UPDATE seq_counters SET val = MAX(val, COALESCE((SELECT MAX(COALESCE(seq, rowid)) FROM tasks), 0)) "
                            "WHERE name = 'tasks'"
                        )
                        conn.execute(
                            """
                            CREATE TRIGGER IF NOT EXISTS tasks_assign_seq
                            AFTER INSERT ON tasks
                            WHEN NEW.seq IS NULL
                            BEGIN
                                UPDATE seq_counters SET val = val + 1 WHERE name = 'tasks';
                                UPDATE tasks SET seq = (SELECT val FROM seq_counters WHERE name = 'tasks') WHERE id = NEW.id;
                            END
                            """
                        )
                        _record_migration(conn, _WAVE_A_SCHEMA_VERSION, "v35_wave_a_indexes_and_task_seq")
                        conn.execute("COMMIT")
                    except BaseException:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        raise
                from . import discussion_v36
                discussion_v36.setup(self, conn=conn)
                if _STORE_SCHEMA_VERSION not in applied_versions:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        _record_migration(conn, _STORE_SCHEMA_VERSION, "v36_p1a_discussion_and_envelopes")
                        conn.execute("COMMIT")
                    except BaseException:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        raise
                _, cur_uv = _read_db_versions(conn)
                if cur_uv < _STORE_SCHEMA_VERSION:
                    conn.execute(f"PRAGMA user_version = {int(_STORE_SCHEMA_VERSION)}")
                final_versions = _read_db_versions(conn)
            final_key = _db_identity_key(self.db_path)
            if final_key is not None:
                _INITIALIZED_DBS[final_key] = final_versions

    def _connect(self):
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        configure_connection(conn, self.db_path, timeout_ms=10000, set_journal=False)
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _identity(self, actor):
        identity = self.identities.get(actor)
        if not identity:
            raise Fault(401, "身份无效")
        return identity

    def _is_coordinator(self, actor):
        return bool(self.identities.get(actor, {}).get("coordinator"))

    def is_collaborator(self, actor):
        ident = self.identities.get(actor)
        if not isinstance(ident, dict):
            return False
        if ident.get("member_kind") == "collaborator":
            return True
        return bool(
            ident.get("role") == "user"
            and actor != self.owner_id
            and not ident.get("scopes")
        )

    def _effective_max_tasks(self, actor):
        if self._is_coordinator(actor):
            return self.coordinator_max_tasks
        return self.max_tasks

    def _scope(self, actor, scope):
        if scope not in self._identity(actor)["scopes"]:
            raise Fault(403, "无此项目权限")

    def require_grant(self, conn, actor, identity):
        if is_archived(identity):
            raise Fault(403, "该成员身份已归档停用")
        revision = credential_revision(actor, identity)
        if revision and conn.execute(
                "SELECT 1 FROM persona_revocations WHERE actor=? AND revision IN (?, '*')", (actor, revision)).fetchone():
            raise Fault(403, "该成员的授权已撤销")
        if not revision and conn.execute(
                "SELECT 1 FROM persona_revocations WHERE actor=? AND revision='*'", (actor,)).fetchone():
            raise Fault(403, "该成员的授权已撤销")
        if "lan_deadline" in identity and identity["lan_deadline"] <= time.time():
            raise Fault(403, "该设备授权已到期")
        if identity.get("lan_revoked_path") and Path(identity["lan_revoked_path"]).exists():
            raise Fault(403, "该设备授权已撤销")

    def check_access(self, actor):
        with closing(self._connect()) as conn:
            self.require_grant(conn, actor, self._identity(actor))

    def _thread(self, conn, actor, thread_id):
        if self.is_collaborator(actor):
            raise Fault(403, "协作者无权访问本机讨论帖")
        row = conn.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
        if row is None:
            raise Fault(404, "找不到讨论帖")
        self._scope(actor, row["scope"])
        return row

    def _task(self, conn, actor, task_id):
        if self.is_collaborator(actor):
            raise Fault(403, "协作者无权访问本机任务")
        row = conn.execute(
            "SELECT t.*, p.scope FROM tasks t JOIN threads p ON p.id=t.thread_id WHERE t.id=?" + TASK_ACCESS,
            (task_id,actor,self.owner_id),
        ).fetchone()
        if row is None:
            raise Fault(404, "找不到任务")
        self._scope(actor, row["scope"])
        return row

    def _visible(self, actor, msg):
        identity = self._identity(actor)
        binding = identity.get("bound_task")
        if msg["kind"] == "peer_chat" and (binding or actor not in {self.owner_id,msg["actor"],msg["target"]}):
            return False  # Paired devices read direct correspondence through the active link's inbox.
        if binding and identity.get("external_task_only"):
            if msg["task_id"] != binding["id"] or msg["kind"] == "chat":
                return False
        if binding and msg["task_id"] not in (None, binding["id"]):
            return False
        return msg["kind"] not in PRIVATE or actor in {msg["actor"], msg["target"]}

    def _parent(self, conn, actor, thread_id, data):
        parent_id = string(data, "parent_id", required=False, limit=128)
        if not parent_id:
            return None
        row = conn.execute(
            "SELECT m.* FROM messages m WHERE m.id=? AND m.thread_id=?" + MESSAGE_ACCESS,
            (parent_id, thread_id, actor, self.owner_id)
        ).fetchone()
        if row is None or not self._visible(actor, row):
            raise Fault(400, "找不到本帖中的可见父消息")
        return row

    def _message(self, conn, thread_id, kind, actor, text, *, target=None, task=None,
                 parent=None, details=None, ingress=None, _from_sync=False,
                 actor_node_id="", turn_chain_id="", hop_count=0):
        if task and not parent:
            row = conn.execute(
                "SELECT id FROM messages WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (task,)
            ).fetchone()
            parent = row["id"] if row else None
        now = timestamp()
        msg_id = uid()
        clean_details = dict(details) if isinstance(details, dict) else {}
        clean_node = str(actor_node_id or "").strip().lower()[:128]
        clean_chain = str(turn_chain_id or "").strip()[:128]
        clean_hop = int(hop_count) if isinstance(hop_count, int) and not isinstance(hop_count, bool) and hop_count >= 0 else 0
        conn.execute(
            "INSERT INTO messages("
            "id,thread_id,task_id,parent_id,actor,target,kind,text,at,details,"
            "actor_node_id,turn_chain_id,hop_count"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                msg_id, thread_id, task, parent, actor, target, kind, text, now, as_json(clean_details),
                clean_node, clean_chain, clean_hop,
            ),
        )
        if ingress is not None:
            conn.execute("INSERT INTO message_ingress(message_id,ingress) VALUES (?,?)", (msg_id, ingress))
        conn.execute("UPDATE threads SET updated_at=? WHERE id=?", (now, thread_id))
        if not _from_sync and kind not in PRIVATE and kind != "peer_chat":
            trow = conn.execute("SELECT scope, title FROM threads WHERE id=?", (thread_id,)).fetchone()
            self._queue_sync_op({
                "entity_type": "message",
                "entity_id": msg_id,
                "op_kind": "insert",
                "scope": "owner_full",
                "room_id": "",
                "payload": {
                    "id": msg_id,
                    "message_id": msg_id,
                    "thread_id": thread_id,
                    "thread_title": trow["title"] if trow is not None else "",
                    "scope": trow["scope"] if trow is not None else self._default_sync_scope(),
                    "task_id": task,
                    "parent_id": parent,
                    "actor": actor,
                    "target": target,
                    "kind": kind,
                    "text": text,
                    "at": now,
                    "details": clean_details,
                    "actor_node_id": clean_node,
                    "turn_chain_id": clean_chain,
                    "hop_count": clean_hop,
                },
            })
        return msg_id

    @staticmethod
    def _public_task(row, actor):
        result = dict(row)
        result["lease_state"] = None
        if row["status"] in ACTIVE:
            result["lease_state"] = "current" if (row["lease_end"] or 0) > time.time() else "elapsed"
        for private in ("lease", "lease_end", "recovery_required"):
            result.pop(private, None)
        result["approved"] = bool(result["approved"])
        # Project clues may be updated by a private clarification.
        if actor not in {row["actor"], row["target"]}:
            result.pop("hint", None)
        return result

    def _read_thread(self, conn, actor, thread):
        result = self._thread_summary(actor, thread)
        result["messages"] = []
        rows = conn.execute(
            "SELECT m.*,i.ingress FROM messages m LEFT JOIN message_ingress i ON m.id=i.message_id "
            "WHERE m.thread_id=?" + MESSAGE_ACCESS + "ORDER BY m.rowid", (thread["id"],actor,self.owner_id))
        for row in rows:
            if self._visible(actor, row):
                message = dict(row) | {"details": json.loads(row["details"])}
                if message["ingress"] is None:
                    del message["ingress"]
                result["messages"].append(message)
        binding = self._identity(actor).get("bound_task")
        result["tasks"] = [
            self._discussion_task(conn, dict(row) | {"scope": thread["scope"]}, actor) for row in
            conn.execute("SELECT t.* FROM tasks t WHERE thread_id=?" + TASK_ACCESS + "ORDER BY t.rowid",
                         (thread["id"],actor,self.owner_id))
            if not binding or row["id"] == binding["id"]
        ]
        return result

    def _thread_summary(self, actor, thread):
        if self._identity(actor).get("external_task_only"):
            return {"id": thread["id"], "scope": thread["scope"], "title": "已授权的只读问答"}
        return dict(thread)

    def _create_thread(self, conn, actor, data, *, _from_sync=False):
        identity = self._identity(actor)
        self.require_grant(conn, actor, identity)
        if self.is_collaborator(actor) or identity.get("member_kind") in {"collaborator", "byoa_agent"}:
            raise Fault(403, "协作者或外部受限成员无权创建讨论帖")
        if identity.get("bound_task") or identity.get("external_task_only"):
            raise Fault(403, "外部受托身份无权创建讨论帖")
        if identity["role"] == "user":
            if identity.get("is_owner") is False and actor != self.owner_id:
                raise Fault(403, "仅机主或授权成员可以开帖")
        elif identity["role"] == "agent":
            if not self._is_coordinator(actor) and not identity.get("can_initiate"):
                raise Fault(403, "该成员尚未获授开帖权限（can_initiate）")
        else:
            raise Fault(403, "无权创建讨论帖")
        scope = string(data, "scope", limit=128)
        self._scope(actor, scope)
        title = string(data, "title", limit=240)
        raw_hops = data.get("max_agent_hops", 2)
        if raw_hops is None:
            raw_hops = 2
        if type(raw_hops) is not int or not (0 <= raw_hops <= 8):
            raise Fault(400, "max_agent_hops 须为 0 至 8 之间的整数")
        thread_id, now = uid(), timestamp()
        conn.execute(
            "INSERT INTO threads(id, title, scope, actor, created_at, updated_at, max_agent_hops) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (thread_id, title, scope, actor, now, now, raw_hops),
        )
        conn.execute(
            "INSERT OR IGNORE INTO thread_participants("
            "thread_id, actor, node_id, invited_by, context_mode, joined_at"
            ") VALUES (?, ?, '', ?, 'summary_and_vault', ?)",
            (thread_id, actor, actor, now),
        )
        if not _from_sync:
            self._queue_sync_op({
                "entity_type": "thread",
                "entity_id": thread_id,
                "op_kind": "upsert",
                "scope": "owner_full",
                "room_id": "",
                "payload": {
                    "id": thread_id,
                    "thread_id": thread_id,
                    "title": title,
                    "scope": scope,
                    "actor": actor,
                    "max_agent_hops": raw_hops,
                    "created_at": now,
                    "updated_at": now,
                },
            })
        return {"id": thread_id}

    def _recipient(self, conn, target, scope, agent_only=False):
        identity = self.identities.get(target)
        if not identity or scope not in identity["scopes"] or (agent_only and identity["role"] != "agent"):
            raise Fault(403, "接收者无权处理本项目")
        if is_archived(identity):
            raise Fault(403, "接收者身份已归档停用")
        if identity.get("pairing_status") in {"revoked", "expired", "code-expired"}:
            raise Fault(403, "接收者的配对授权已结束")
        # A migrated member can have a retired legacy LAN ticket and a current paired grant.
        if not (identity.get("lan_revision") and identity.get("pairing_policy")):
            self.require_grant(conn, target, identity)

    def _validate_acceptor(self, conn, thread, target, raw_acceptor):
        if raw_acceptor in (None, ""):
            return None
        acceptor = string({"acceptor_id": raw_acceptor}, "acceptor_id", limit=128)
        if acceptor == target:
            raise Fault(400, "执行者不能被指定为验收人")
        if acceptor in self.identities:
            if is_archived(self.identities[acceptor]):
                raise Fault(403, "指定的验收人已归档停用")
            if thread["scope"] not in self.identities[acceptor].get("scopes", ()):
                raise Fault(403, "指定的验收人无本项目权限")
            return acceptor
        subj = conn.execute("SELECT id, owner FROM relay_subjects WHERE id=?", (acceptor,)).fetchone()
        if subj and subj["owner"] == self.owner_id:
            return acceptor
        if any(r[1] == "pairing" for r in conn.execute("PRAGMA database_list")):
            grant = conn.execute("SELECT scope FROM pairing.grants WHERE actor=? AND revoked=0", (acceptor,)).fetchone()
            if grant and grant["scope"] == thread["scope"]:
                return acceptor
        raise Fault(400, "指定的验收人不存在或无权参与本项目")

    def _dispatch(self, conn, actor, thread, data, *, task_id=None):
        identity = self._identity(actor)
        if self.is_collaborator(actor) or (identity.get("is_owner") is False and actor != self.owner_id and not self._is_coordinator(actor)):
            raise Fault(403, "仅机主或授权统筹官可以派发任务")
        target = string(data, "target", limit=128)
        self._recipient(conn, target, thread["scope"], agent_only=True)
        if self.identities[target].get("external_task_only"):
            raise Fault(403, "此成员只受托处理原问题，新问题需要另行委托")
        acceptor_id = self._validate_acceptor(conn, thread, target, data.get("acceptor_id"))
        parent = self._parent(conn, actor, thread["id"], data)
        count = conn.execute("SELECT count(*) FROM tasks WHERE thread_id=?", (thread["id"],)).fetchone()[0]
        if count >= self._effective_max_tasks(actor):
            raise Fault(409, "本帖已达到任务数上限")
        source_task = self._task(conn, actor, parent["task_id"]) if parent and parent["task_id"] else None
        identity = self._identity(actor)
        if identity["role"] == "agent":
            if self._is_coordinator(actor):
                self.require_grant(conn, actor, identity)
                self._scope(actor, thread["scope"])
            elif source_task:
                self._lease(actor, source_task, data)
            elif not (identity.get("can_initiate") and count == 0
                      and (parent is None or parent["actor"] == actor)):
                raise Fault(403, "该身份不能在此帖发起根任务")
        depth = source_task["depth"] + 1 if source_task else 1
        if depth > self.max_depth:
            raise Fault(409, "已达到递归派发深度上限")
        goal = string(data, "goal")
        hint = string(data, "hint", limit=2000, required=data.get("mode") != "question")
        context = string(data, "context", required=False)
        acceptance = string(data, "acceptance")
        action = string(data, "action", limit=32)
        version = string(data, "version", limit=128)
        if action not in ACTIONS:
            raise Fault(400, "未知任务动作")
        status = "queued" if action in READONLY_ACTIONS else "decision"
        task_id = task_id or uid()
        parent_id = parent["id"] if parent else None
        conn.execute(
            "INSERT INTO tasks(id,thread_id,actor,target,goal,hint,context,acceptance,action,version,depth,"
            "parent_id,status,enqueued_at,acceptor_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, thread["id"], actor, target, goal, hint, context, acceptance, action, version,
             depth, parent_id, status, timestamp(), acceptor_id),
        )
        msg = self._message(conn, thread["id"], "dispatch", actor, goal, target=target,
                            task=task_id, parent=parent_id)
        if status == "decision":
            self._message(conn, thread["id"], "decision", "relay", self._decision_text(action, version),
                          target=self.owner_id, task=task_id, details={"action": action, "version": version})
        return {"id": task_id, "message_id": msg}

    def _discussion_task(self, conn, row, actor):
        result = self._public_task(row, actor)
        step = conn.execute("SELECT * FROM discussion_steps WHERE task_id=?", (row["id"],)).fetchone()
        if step:
            result["discussion"] = dict(step)
            if step["stage"] != "direct":
                participants = dict(conn.execute("""SELECT s.stage,t.target FROM discussion_steps s
                    JOIN tasks t ON t.id=s.task_id WHERE s.root_id=?""", (step["root_id"],)).fetchall())
                result["discussion"].update(lead=participants["ask"], peer=participants["answer"])
                discussion = result["discussion"]
                if discussion["stage"].startswith("answer_"):
                    discussion["stage"] = "answer"
                self._round_context(conn, discussion, actor)
        return result

    def _round_context(self, conn, step, actor):
        policy = conn.execute("SELECT max_followups FROM discussion_policy WHERE root_id=?",
                              (step["root_id"],)).fetchone()
        if not policy:
            return  # In-flight consultations from the original three-stage protocol.
        rounds = conn.execute("""
            SELECT r.number,r.answer_task_id,r.reply_id,s.question,m.text AS answer
            FROM discussion_rounds r JOIN discussion_steps s ON s.task_id=r.answer_task_id
            LEFT JOIN messages m ON m.id=r.reply_id WHERE r.root_id=? ORDER BY r.number
        """, (step["root_id"],)).fetchall()
        number = next((r["number"] for r in rounds if r["answer_task_id"] == step["task_id"]),
                      len(rounds) if step["stage"] == "summary" else 1)
        # A device bound to an older question only sees exchanges preceding its own turn.
        prior = [r for r in rounds if r["reply_id"] and
                 (r["number"] < number or (step["stage"] == "summary" and r["number"] == number))]
        available = policy["max_followups"] - (number - 1)
        if step["stage"] == "summary" and available:
            root = conn.execute("""SELECT t.actor,COALESCE(t.seq, t.rowid) AS sequence,t.depth,p.scope,
                (SELECT count(*) FROM tasks WHERE thread_id=t.thread_id) AS task_count
                FROM tasks t JOIN threads p ON p.id=t.thread_id WHERE t.id=?""", (step["root_id"],)).fetchone()
            member = self.identities.get(step["peer"], {})
            available = min(available, max(0, self._effective_max_tasks(root["actor"]) - root["task_count"]))
            if (root["depth"] >= self.max_depth or root["scope"] not in member.get("scopes", ())
                    or not self._consultation_allowed(member, root["actor"])):
                available = 0
            viewer = self._identity(actor)
            if viewer.get("bound_task") and actor == step["lead"]:
                watermark = viewer.get("follow_after")
                if watermark is None or root["actor"] != self.owner_id or root["sequence"] <= watermark:
                    # An exact-task grant can provide the final reply without extending the grant.
                    available = 0
        step.update(round=number, exchanges=[{"question": r["question"], "answer": r["answer"]} for r in prior],
                    remaining_followups=available)
        if step["stage"] == "summary" and prior and prior[-1]["number"] == number:
            step["reply_to"] = prior[-1]["reply_id"]

    def _consultation_allowed(self, member, issuer):
        if member.get("pairing_policy") == "follow-owner":
            return issuer == self.owner_id and member.get("pairing_status") in {"pending", "paired"}
        return member.get("pairing_policy") != "single" and not member.get("bound_task")

    def _start_task(self, conn, actor, thread, data, *, task_id=None):
        peer = string(data, "peer", required=False, limit=128)
        mode = string(data, "mode", required=False, limit=32)
        if mode not in ("", "question"):
            raise Fault(400, "未知任务模式")
        if "quote_parent" in data:
            if data["quote_parent"] is not True or actor != self.owner_id or mode != "question" or peer:
                raise Fault(400, "引用原文仅用于机主向一位成员提问")
            parent = self._parent(conn, actor, thread["id"], data)
            if parent is None or parent["kind"] not in {"chat", "succeeded", "dispatch", "followup"}:
                raise Fault(400, "请选择本帖一条公开发言")
            quote = as_json({"发言人": parent["actor"], "原文": parent["text"]})
            context = string(data, "context", required=False)
            data = {**data, "context": "\n".join(filter(None, [context, quote]))}
        if not (peer or mode):
            return self._dispatch(conn, actor, thread, data, task_id=task_id)
        if any(PRIVATE_MATERIAL.search(string(data, field, required=False))
               for field in ("goal", "hint", "context", "acceptance")):
            raise Fault(400, "请使用可在原帖共享的材料，移除私人标识、路径和凭据")
        if data.get("action") != "inspect":
            raise Fault(400, "问答只支持只读操作")
        if peer:
            limit = data.get("max_followups", 2)
            if type(limit) is not int or not 0 <= limit <= 2:
                raise Fault(400, "max_followups 应为 0 至 2 的整数")
            self._recipient(conn, peer, thread["scope"], agent_only=True)
            if peer == string(data, "target", limit=128):
                raise Fault(400, "会商需要两个不同的成员")
            count = conn.execute("SELECT count(*) FROM tasks WHERE thread_id=?", (thread["id"],)).fetchone()[0]
            if count + 3 > self._effective_max_tasks(actor):
                raise Fault(409, "本帖剩余任务数不足以完成会商")
        root = self._dispatch(conn, actor, thread, data, task_id=task_id)
        tid = root["id"]
        conn.execute("INSERT INTO discussion_steps(task_id,root_id,stage) VALUES(?,?,?)",
                     (tid, tid, "summary" if peer else "direct"))
        if not peer:
            return root
        if self._task(conn, actor, tid)["depth"] >= self.max_depth:
            raise Fault(409, "会商将超过子任务深度限制")
        lead = string(data, "target", limit=128)
        for member in (peer, lead):
            if not self._consultation_allowed(self._identity(member), actor):
                raise Fault(403, "该成员需要有效的机主会商授权")
        conn.execute("UPDATE tasks SET status='waiting_peer' WHERE id=?", (tid,))
        conn.execute("INSERT INTO discussion_policy VALUES(?,?)", (tid, limit))
        for stage, sender, recipient, state in (
            ("ask", actor, lead, "queued"), ("answer", lead, peer, "waiting_peer")
        ):
            child = uid()
            conn.execute("""
                INSERT INTO tasks(id,thread_id,actor,target,goal,hint,context,acceptance,action,version,
                                  depth,parent_id,status,enqueued_at)
                SELECT ?,thread_id,?,?,goal,hint,context,acceptance,action,version,
                       depth+1,?,?,enqueued_at FROM tasks WHERE id=?
                """, (child, sender, recipient, root["message_id"], state, tid))
            conn.execute("INSERT INTO discussion_steps(task_id,root_id,stage) VALUES(?,?,?)", (child, tid, stage))
            if stage == "answer":
                conn.execute("INSERT INTO discussion_rounds VALUES(?,1,?,NULL)", (tid, child))
            if stage == "ask":
                self._message(conn, thread["id"], "dispatch", actor, f"请就本次会商向 {peer} 提一个具体问题。",
                              target=recipient, task=child, parent=root["message_id"])
        return root

    def _advance_discussion(self, conn, task, status, text, message):
        step = conn.execute("SELECT * FROM discussion_steps WHERE task_id=?", (task["id"],)).fetchone()
        if (not step or step["stage"] in ("direct", "summary")
                or status not in ("failed", "succeeded")):
            return
        root_id, thread = step["root_id"], task["thread_id"]
        if status == "failed":
            for pending in conn.execute("""SELECT t.id FROM tasks t JOIN discussion_steps s ON t.id=s.task_id
                                           WHERE s.root_id=? AND t.status='waiting_peer'""", (root_id,)).fetchall():
                conn.execute("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", (timestamp(), pending["id"]))
                self._message(conn, thread, "failed", "relay", "会商中止。请查看上一条参与者回执。",
                              task=pending["id"], parent=message)
            return
        if len(text) > 4000:
            raise Fault(400, "会商发言最多 4000 字")
        asking = step["stage"] == "ask"
        if not asking:
            conn.execute("UPDATE discussion_rounds SET reply_id=? WHERE answer_task_id=?", (message, task["id"]))
        next_task = conn.execute("""SELECT t.id,t.target FROM tasks t JOIN discussion_steps s ON t.id=s.task_id
                                    WHERE s.root_id=? AND s.stage=? AND t.status='waiting_peer'""",
                                 (root_id, "answer" if asking else "summary")).fetchone()
        if next_task is None:
            raise Fault(409, "会商下一步当前无法领取")
        conn.execute("UPDATE discussion_steps SET question=?,answer=? WHERE task_id=?",
                     (text if asking else step["question"], "" if asking else text, next_task["id"]))
        conn.execute("UPDATE tasks SET status='queued' WHERE id=?", (next_task["id"],))
        self._message(conn, thread, "dispatch" if asking else "peer_reply", task["target"], text,
                      task=next_task["id"], target=next_task["target"], parent=message)

    def _followup(self, conn, actor, task, data, details, ingress):
        # Lease and target are checked by _event before reaching this transition.
        if data.keys() - {"key", "lease", "status", "text", "reply_to", "details"}:
            raise Fault(400, "追问只能使用原会商成员和已收到的答复")
        step = self._discussion_task(conn, task, actor).get("discussion", {})
        if (step.get("stage") != "summary" or step.get("lead") != actor or task["action"] != "inspect"
                or task["status"] != "running" or not step.get("reply_to")
                or string(data, "reply_to", limit=128) != step["reply_to"]):
            raise Fault(409, "追问必须指向本轮已收到的同一成员答复")
        peer = step["peer"]
        self._recipient(conn, peer, task["scope"], agent_only=True)
        if not self._consultation_allowed(self._identity(peer), task["actor"]):
            raise Fault(403, "对方已无本次会商的跟随授权")
        if step["remaining_followups"] <= 0:
            raise Fault(409, "本次会商或本帖追问已达上限，请收束")
        string(data, "text", limit=4000)
        question = data["text"]
        child, number = uid(), step["round"] + 1
        msg = self._message(conn, task["thread_id"], "followup", actor, question, task=task["id"],
                            target=peer, parent=step["reply_to"], details=details, ingress=ingress)
        conn.execute("""
            INSERT INTO tasks(id,thread_id,actor,target,goal,hint,context,acceptance,action,version,
                              depth,parent_id,status,enqueued_at)
            SELECT ?,thread_id,?,?,goal,hint,context,acceptance,action,version,depth+1,?,'queued',?
            FROM tasks WHERE id=?
        """, (child, actor, peer, msg, timestamp(), task["id"]))
        conn.execute("INSERT INTO discussion_steps(task_id,root_id,stage,question) VALUES(?,?,?,?)",
                     (child, task["id"], f"answer_{number}", question))
        conn.execute("INSERT INTO discussion_rounds VALUES(?,?,?,NULL)", (task["id"], number, child))
        # Each fresh lead turn has its own start/lease. Earlier starts remain in the thread log.
        conn.execute("""UPDATE tasks SET status='waiting_peer',lease=NULL,lease_end=NULL,claimed_at=NULL,
                     started_at=NULL,recovery_required=0 WHERE id=?""", (task["id"],))
        self._message(conn, task["thread_id"], "dispatch", actor, question, task=child, target=peer, parent=msg)
        return {"id": msg, "status": "waiting_peer", "answer_task_id": child}

    def _enable_followups(self, conn, actor, task, data):
        if actor != self.owner_id or self._identity(actor)["role"] != "user" or task["actor"] != actor:
            raise Fault(403, "只有原派单机主可启用会商追问")
        limit = data.get("max_followups")
        if type(limit) is not int or not 0 <= limit <= 2:
            raise Fault(400, "max_followups 应为 0 至 2 的整数")
        steps = dict(conn.execute("""SELECT stage,task_id FROM discussion_steps WHERE root_id=?""",
                                  (task["id"],)).fetchall())
        if (steps.get("summary") != task["id"] or not {"ask", "answer"} <= steps.keys()
                or task["action"] != "inspect" or task["status"] not in {"waiting_peer", "queued", "accepted", "running"}):
            raise Fault(409, "只支持尚未收束的只读会商根任务")
        existing = conn.execute("SELECT max_followups FROM discussion_policy WHERE root_id=?", (task["id"],)).fetchone()
        if existing:
            if existing[0] != limit:
                raise Fault(409, "这次会商已设置追问上限")
        else:
            answer_task = self._task(conn, actor, steps["answer"])
            reply = conn.execute("""SELECT id FROM messages WHERE task_id=? AND kind='succeeded' AND actor=?""",
                                 (steps["answer"], answer_task["target"])).fetchone()
            conn.execute("INSERT INTO discussion_policy VALUES(?,?)", (task["id"], limit))
            conn.execute("INSERT INTO discussion_rounds VALUES(?,1,?,?)",
                         (task["id"], steps["answer"], reply[0] if reply else None))
        return {"id": task["id"], "max_followups": limit}

    @staticmethod
    def _decision_text(action, version):
        return f"请机主决定是否批准「{ACTION_LABELS[action]}」版本 {version}。批准后可领取，拒绝将结束任务。"

    def _claim_owner(self, conn, actor, data, now):
        instance = data.get("instance")
        if "instance" in data:
            try:
                if not isinstance(instance, str) or str(uuid.UUID(instance)) != instance:
                    raise ValueError
            except ValueError:
                raise Fault(400, "工作日志实例标识无效") from None
        owner = conn.execute("SELECT instance FROM worker_owners WHERE actor=?", (actor,)).fetchone()
        if owner:
            if instance != owner["instance"]:
                raise Fault(403, "此身份已绑定其他工作日志，请使用原日志或由机主核对迁移")
        elif instance:
            active = conn.execute("SELECT 1 FROM tasks WHERE target=? AND status IN ('accepted','running')"
                                  " AND lease_end>? LIMIT 1", (actor, now)).fetchone()
            if active:
                raise Fault(409, "原执行者仍持有效租约，请等待完成后再绑定日志")
            conn.execute("INSERT INTO worker_owners VALUES(?,?)", (actor, instance))

    def _claim(self, conn, actor, ingress, data, task_id=None, *, peer_direct=False):
        identity = self._identity(actor)
        if identity["role"] != "agent":
            raise Fault(403, "仅工作进程可以领任务")
        scopes = identity["scopes"]
        if not scopes:
            return {"task": None}
        slots = ",".join("?" for _ in scopes)
        binding = identity.get("bound_task")
        bound_filter = (
            "AND t.id=? AND t.thread_id=? "
            "AND (t.action='inspect' OR (t.action='product' AND EXISTS (SELECT 1 FROM messages m "
            "WHERE m.task_id=t.id AND m.actor=t.target AND m.kind='decision'))) "
            if binding else ""
        )
        bound_params = (binding["id"], binding["thread_id"]) if binding else ()
        exact_filter = "AND t.id=? " if task_id is not None else ""
        if not peer_direct:
            exact_filter += "AND NOT EXISTS (SELECT 1 FROM peer_link_items i WHERE i.task=t.id) "
        exact_params = (task_id,) if task_id is not None else ()
        now = time.time()
        if not peer_direct:
            self._claim_owner(conn, actor, data, now)
        row = conn.execute(
            f"SELECT t.*,p.scope FROM tasks t JOIN threads p ON p.id=t.thread_id WHERE p.scope IN ({slots}) "
            f"AND t.target=? {bound_filter}{exact_filter}AND (t.action IN ('inspect','plan') OR t.approved=1) AND (t.status='queued' OR "
            "(t.status IN ('accepted','running') AND t.lease_end<=?)) ORDER BY t.rowid LIMIT 1",
            (*scopes, actor, *bound_params, *exact_params, now),
        ).fetchone()
        if row is None:
            return {"task": None}
        previous = "running" if row["recovery_required"] else row["status"]
        lease = secrets.token_urlsafe(24)
        end = now + self.lease_seconds
        conn.execute(
            "UPDATE tasks SET status='accepted',claimed_at=COALESCE(claimed_at,?),lease=?,lease_end=?,"
            "recovery_required=? WHERE id=?",
            (timestamp(now), lease, end, previous == "running", row["id"]),
        )
        notice = "已接单。" if row["status"] == "queued" else "租约到期后重新接单，核对本地执行记录。"
        self._message(conn, row["thread_id"], "accepted", actor, notice, task=row["id"], target=row["actor"],
                      ingress=ingress)
        task = self._discussion_task(conn, self._task(conn, actor, row["id"]), actor)
        if "discussion" in task and not binding:
            step = task["discussion"]
            # Use only publicly delivered answers that predate this request. Late replies to
            # concurrent requests cannot change a queued turn's input after it is re-claimed.
            history = conn.execute("""
                SELECT t.goal,m.text FROM messages m JOIN tasks t ON t.id=m.task_id
                JOIN discussion_steps s ON s.task_id=t.id
                WHERE t.thread_id=? AND s.stage IN ('direct','summary') AND m.kind='succeeded'
                AND m.rowid < (SELECT min(rowid) FROM messages WHERE task_id=?)
                AND NOT EXISTS (SELECT 1 FROM peer_link_items i WHERE i.task=t.id)
                ORDER BY m.rowid DESC LIMIT 3""", (task["thread_id"], step["root_id"])).fetchall()
            step["history"] = [{"topic": r["goal"][:500], "reply": r["text"][:1200]} for r in reversed(history)]
        task.update(lease=lease, expires_at=timestamp(end), lease_seconds=self.lease_seconds,
                    previous_status=previous)
        return {"task": task}

    def _lease(self, actor, task, data):
        if task["target"] != actor:
            raise Fault(403, "任务未分配给此身份")
        lease = string(data, "lease", limit=256)
        if task["status"] == "cancelled":
            raise Fault(409, "任务已取消，请立即中止执行")
        if (task["status"] not in ACTIVE or task["lease_end"] <= time.time()
                or not secrets.compare_digest((task["lease"] or "").encode(), lease.encode())):
            raise Fault(409, "租约失效，请重新领取后核对执行记录")

    @staticmethod
    def format_verifiable_receipt(row, *, task=None, answer=None):
        anchor = json.loads(row["external_anchor"]) if row["external_anchor"] else None
        relay_pub = row["relay_public_key"]
        dev_pub = row["device_public_key"]
        bundle = {
            "protocol": "relaydesk.receipt.v1",
            "task_id": row["task_id"],
            "thread_id": row["thread_id"],
            "mandate_id": row["mandate_id"],
            "message_id": row["message_id"],
            "actor": row["actor"],
            "ledger_seq": row["ledger_seq"],
            "request_sha256": row["request_sha256"],
            "answer_sha256": row["answer_sha256"],
            "submitted_at": row["submitted_at"],
            "proof_tier": row["proof_tier"],
            "device_public_key": dev_pub,
            "device_signature": row["device_signature"],
            "relay_public_key": relay_pub,
            "relay_signature": row["relay_signature"],
            "external_anchor": anchor,
            "relay_signing_available": bool(row["relay_signature"]),
        }
        if relay_pub:
            bundle["relay_fingerprint"] = hashlib.sha256(bytes.fromhex(relay_pub)).hexdigest()
        if dev_pub:
            bundle["device_fingerprint"] = hashlib.sha256(bytes.fromhex(dev_pub)).hexdigest()
        if not row["relay_signature"]:
            bundle["signing_note"] = "optional_crypto_unavailable"
        if answer is not None:
            bundle["answer"] = answer
        if task is not None:
            bundle["acceptance"] = {
                "acceptor_id": task["acceptor_id"],
                "acceptance_status": task["acceptance_status"],
                "accepted_by": task["accepted_by"],
                "accepted_at": task["accepted_at"],
                "acceptance_note": task["acceptance_note"],
            }
        return bundle

    def _prepare_receipt_proof(self, conn, actor, task, text, details):
        from .binding_proof import (
            answer_digest,
            public_details,
            relay_signing_key,
            request_digest,
            validate_external_anchor,
            verify_device_receipt_signature,
        )

        task_id = task["id"]
        mandate_row = conn.execute(
            """SELECT m.id, d.public_key AS device_key FROM relay_mandates m
               JOIN relay_devices d ON d.id=m.device WHERE m.task=?""",
            (task_id,),
        ).fetchone()
        mandate_id = mandate_row["id"] if mandate_row else None
        bound_device_key = mandate_row["device_key"] if mandate_row else None

        external_anchor = validate_external_anchor(details.get("external_anchor"))
        device_sig = details.get("device_signature")
        device_pub = details.get("device_public_key")
        if device_pub is not None and device_sig is None:
            raise Fault(400, "提供 device_public_key 时须同时提供 device_signature")

        req_sha = request_digest(task["goal"], task["hint"], task["context"])
        ans_sha = answer_digest(text)
        effective_device_key = None
        if device_sig is not None:
            if not isinstance(device_sig, str):
                raise Fault(400, "device_signature 须为字符串")
            if bound_device_key is not None:
                if device_pub is not None and device_pub != bound_device_key:
                    raise Fault(403, "设备公钥与委托绑定的设备公钥不符")
                effective_device_key = bound_device_key
            else:
                if not isinstance(device_pub, str) or not device_pub:
                    raise Fault(400, "提交 device_signature 时须附带 device_public_key")
                effective_device_key = device_pub
            effective_device_key = verify_device_receipt_signature(
                {
                    "task_id": task_id,
                    "thread_id": task["thread_id"],
                    "mandate_id": mandate_id,
                    "actor": actor,
                    "request_sha256": req_sha,
                    "answer_sha256": ans_sha,
                    "external_anchor": external_anchor,
                },
                effective_device_key,
                device_sig,
            )

        if device_sig is not None:
            proof_tier = "bilateral_signed"
        elif external_anchor is not None:
            proof_tier = "platform_anchored"
        else:
            proof_tier = "relay_signed"

        relay_key = relay_signing_key(self.state_dir, create=True)
        relay_pub = public_details(relay_key)["public_key"] if relay_key is not None else None
        if relay_pub is not None and effective_device_key == relay_pub:
            raise Fault(403, "设备公钥不能与中继公钥相同")

        return {
            "mandate_id": mandate_id,
            "request_sha256": req_sha,
            "answer_sha256": ans_sha,
            "proof_tier": proof_tier,
            "device_public_key": effective_device_key,
            "device_signature": device_sig,
            "relay_key": relay_key,
            "relay_public_key": relay_pub,
            "external_anchor": external_anchor,
        }

    def _event(self, conn, actor, task, data, ingress):
        self._lease(actor, task, data)
        status = string(data, "status", limit=32)
        text = string(data, "text")
        details = data.get("details", {})
        if not isinstance(details, dict) or len(as_json(details)) > 24576:
            raise Fault(400, "details 必须为有限大小的对象")
        if conn.execute("SELECT 1 FROM discussion_steps WHERE task_id=?", (task["id"],)).fetchone():
            if status in ("succeeded", "followup"):
                # Retain the author's formatting after validating the shared text field above.
                text = data["text"]
            if PRIVATE_MATERIAL.search(text) or PRIVATE_MATERIAL.search(as_json(details)):
                raise Fault(400, "会商回帖包含私人信息，请只提交可共享的正文和依据")
        if status == "followup":
            return self._followup(conn, actor, task, data, details, ingress)
        if status not in EVENTS or (status == "succeeded" and task["status"] != "running"):
            raise Fault(409, "不支持该状态转换")
        if self._identity(actor).get("bound_task"):
            if status == "decision" and details.get("version", task["version"]) != task["version"]:
                raise Fault(403, "联调任务动作版本已绑定")
            if task["action"] == "product" and status != "failed":
                raise Fault(403, "结果未知的联调任务仅可关闭")
        task_id = task["id"]
        now = timestamp()
        target = task["actor"]
        proof = None
        if status == "succeeded":
            proof = self._prepare_receipt_proof(conn, actor, task, text, details)
        if status == "running":
            conn.execute("UPDATE tasks SET status=?,started_at=COALESCE(started_at,?) WHERE id=?",
                         (status, now, task_id))
        else:
            conn.execute("UPDATE tasks SET status=?,lease=NULL,lease_end=NULL,recovery_required=0 WHERE id=?",
                         (status, task_id))
            if status == "succeeded":
                effective_acceptor = task["acceptor_id"] or task["actor"]
                conn.execute(
                    "UPDATE tasks SET finished_at=?,acceptance_status='pending',acceptor_id=? WHERE id=?",
                    (now, effective_acceptor, task_id),
                )
                if proof["mandate_id"]:
                    conn.execute(
                        "UPDATE relay_mandates SET acceptance_status='pending',acceptor_id=COALESCE(acceptor_id,?) "
                        "WHERE id=?",
                        (effective_acceptor, proof["mandate_id"]),
                    )
            elif status == "failed":
                conn.execute("UPDATE tasks SET finished_at=? WHERE id=?", (now, task_id))
            elif status == "decision":
                action = string(details, "action", limit=32) if "action" in details else task["action"]
                version = string(details, "version", limit=128) if "version" in details else task["version"]
                if action not in ACTIONS:
                    raise Fault(400, "未知任务动作")
                conn.execute("UPDATE tasks SET action=?,version=?,approved=0 WHERE id=?",
                             (action, version, task_id))
                target = self.owner_id
                details = details | {"action": action, "version": version}
                text += "\n" + self._decision_text(action, version)
        msg = self._message(conn, task["thread_id"], status, actor, text,
                            target=target, task=task_id, details=details, ingress=ingress)
        verifiable_receipt = None
        if status == "succeeded" and proof is not None:
            anchor_json = as_json(proof["external_anchor"]) if proof["external_anchor"] is not None else None
            cur = conn.execute(
                """INSERT INTO verifiable_receipts(
                    task_id,thread_id,mandate_id,message_id,actor,request_sha256,answer_sha256,
                    submitted_at,proof_tier,device_public_key,device_signature,relay_public_key,
                    relay_signature,external_anchor
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    task["thread_id"],
                    proof["mandate_id"],
                    msg,
                    actor,
                    proof["request_sha256"],
                    proof["answer_sha256"],
                    now,
                    proof["proof_tier"],
                    proof["device_public_key"],
                    proof["device_signature"],
                    proof["relay_public_key"],
                    None,
                    anchor_json,
                ),
            )
            ledger_seq = cur.lastrowid
            relay_sig = None
            if proof["relay_key"] is not None:
                from .binding_proof import sign_receipt
                relay_sig = sign_receipt(
                    {
                        "task_id": task_id,
                        "thread_id": task["thread_id"],
                        "mandate_id": proof["mandate_id"],
                        "actor": actor,
                        "ledger_seq": ledger_seq,
                        "request_sha256": proof["request_sha256"],
                        "answer_sha256": proof["answer_sha256"],
                        "submitted_at": now,
                        "proof_tier": proof["proof_tier"],
                        "device_public_key": proof["device_public_key"],
                        "device_signature": proof["device_signature"],
                        "external_anchor": proof["external_anchor"],
                    },
                    proof["relay_key"],
                    role="relay",
                )
                conn.execute(
                    "UPDATE verifiable_receipts SET relay_signature=? WHERE ledger_seq=?",
                    (relay_sig, ledger_seq),
                )
            saved_row = conn.execute("SELECT * FROM verifiable_receipts WHERE ledger_seq=?", (ledger_seq,)).fetchone()
            updated_task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            verifiable_receipt = self.format_verifiable_receipt(saved_row, task=updated_task, answer=text)
        self._advance_discussion(conn, task, status, text, msg)
        response = {"id": msg, "status": status}
        if verifiable_receipt is not None:
            response["verifiable_receipt"] = verifiable_receipt
        return response

    def _read_receipt(self, conn, actor, task):
        allowed = {self.owner_id, task["actor"], task["target"], task["acceptor_id"]}
        allowed.discard(None)
        if actor not in allowed:
            raise Fault(403, "仅机主、任务发起者、执行者或指定验收人可查验回执")
        row = conn.execute("SELECT * FROM verifiable_receipts WHERE task_id=?", (task["id"],)).fetchone()
        if row is None:
            raise Fault(404, "该任务尚无已签署的可验证回执")
        answer = None
        if row["message_id"]:
            msg_row = conn.execute("SELECT text FROM messages WHERE id=?", (row["message_id"],)).fetchone()
            if msg_row:
                answer = msg_row["text"]
        return self.format_verifiable_receipt(row, task=task, answer=answer)

    def _accept(self, conn, actor, task, data):
        if data.keys() - {"decision", "note", "key", "override"}:
            raise Fault(400, "验收请求包含未知字段")
        decision = string(data, "decision", limit=32)
        if decision not in ACCEPTANCE_DECISIONS:
            raise Fault(400, "decision 须为 verified 或 disputed")
        note = ""
        if "note" in data and data["note"] is not None:
            note = string(data, "note", required=False, limit=2000)
        override = data.get("override", False)
        if type(override) is not bool:
            raise Fault(400, "override 须为布尔值")
        if actor == task["target"]:
            raise Fault(403, "执行者严禁自我验收")
        if task["status"] != "succeeded":
            raise Fault(409, "只有已交付（succeeded）的任务才能进行验收或争议登记")
        if task["acceptance_status"] in ACCEPTANCE_DECISIONS:
            raise Fault(409, "该任务已完成验收落账，不能以新请求覆盖")

        explicit_acceptor = task["acceptor_id"]
        designated = explicit_acceptor or task["actor"]
        used_override = False
        if actor != designated:
            subj = conn.execute("SELECT owner, is_owner FROM relay_subjects WHERE id=?", (designated,)).fetchone()
            if subj is not None:
                if bool(subj["is_owner"]) and subj["owner"] == actor:
                    pass
                else:
                    raise Fault(403, "此任务指定了第三方注册主体作为验收人，不能由其他身份代为覆盖")
            else:
                if actor != self.owner_id:
                    raise Fault(403, "仅指定验收人可以签收或标记争议")
                mandate = conn.execute(
                    "SELECT issuer, subject FROM relay_mandates WHERE task=?", (task["id"],)
                ).fetchone()
                is_third_party_mandate = bool(mandate and mandate["subject"] != mandate["issuer"])
                is_external_member = bool(self.identities.get(designated, {}).get("external_task_only"))
                if is_third_party_mandate or is_external_member:
                    raise Fault(403, "此任务属于第三方委托或外部指定验收人，机主不能覆盖验收")
                # On personal non-third-party tasks:
                # - If acceptor_id was not explicitly set (or defaulted to actor), owner can verify directly.
                # - If acceptor_id was explicitly set to a distinct personal member, require explicit override=True.
                if explicit_acceptor and explicit_acceptor != task["actor"] and not override:
                    raise Fault(403, "任务已显式指定其他验收人；个人非第三方任务如需机主接管，请传入 override: true")
                used_override = True

        now = timestamp()
        conn.execute(
            "UPDATE tasks SET acceptor_id=?,acceptance_status=?,accepted_by=?,accepted_at=?,acceptance_note=? "
            "WHERE id=?",
            (designated, decision, actor, now, note or None, task["id"]),
        )
        conn.execute(
            "UPDATE relay_mandates SET acceptor_id=COALESCE(acceptor_id,?),acceptance_status=?,accepted_by=?,"
            "accepted_at=?,acceptance_note=? WHERE task=?",
            (designated, decision, actor, now, note or None, task["id"]),
        )
        default_text = "已核验并签收本次交付。" if decision == "verified" else "已标记本次交付为争议，待复核。"
        msg_details = {
            "decision": decision,
            "acceptor_id": designated,
            "accepted_by": actor,
            "owner_override": used_override,
        }
        if note:
            msg_details["note"] = note
        msg = self._message(
            conn,
            task["thread_id"],
            decision,
            actor,
            note or default_text,
            target=task["target"],
            task=task["id"],
            details=msg_details,
        )
        return {
            "id": msg,
            "task_id": task["id"],
            "status": task["status"],
            "acceptor_id": designated,
            "acceptance_status": decision,
            "accepted_by": actor,
            "accepted_at": now,
            "acceptance_note": note or None,
        }

    def _clarify(self, conn, actor, task, data):
        if task["actor"] != actor:
            raise Fault(403, "请由任务发起者澄清项目")
        if task["status"] != "clarification":
            raise Fault(409, "任务当前没有待处理的澄清")
        hint = string(data, "hint", limit=2000)
        protected = task["action"] not in READONLY_ACTIONS
        status = "decision" if protected else "queued"
        # A changed project clue can change the object of a sensitive action. An older
        # decision form must no longer authorize it, even if the verb is identical.
        version = f"{task['version'][:88]}~{uid()}" if protected else task["version"]
        conn.execute("UPDATE tasks SET hint=?,status=?,version=?,approved=0 WHERE id=?",
                     (hint, status, version, task["id"]))
        msg = self._message(conn, task["thread_id"], "clarified", actor, hint,
                            target=task["target"], task=task["id"])
        if protected:
            self._message(conn, task["thread_id"], "decision", "relay",
                          "项目线索已调整。" + self._decision_text(task["action"], version),
                          target=self.owner_id, task=task["id"])
        return {"id": msg, "status": status}

    def _decision(self, conn, actor, task, data):
        if actor != self.owner_id or self._identity(actor)["role"] != "user":
            raise Fault(403, "仅机主本人可以批准")
        action = string(data, "action", limit=32)
        version = string(data, "version", limit=128)
        approve = data.get("approve")
        if type(approve) is not bool:
            raise Fault(400, "approve 需要布尔值")
        if task["status"] != "decision" or (task["action"], task["version"]) != (action, version):
            raise Fault(409, "待决策任务、动作或版本已变更")
        if "decision_id" in data:
            latest = conn.execute("SELECT id FROM messages WHERE task_id=? AND kind='decision' ORDER BY rowid DESC LIMIT 1",
                                  (task["id"],)).fetchone()
            if not latest or latest["id"] != string(data, "decision_id", limit=128):
                raise Fault(409, "该决定已由新的审批请求取代")
        status = "queued" if approve else "failed"
        conn.execute("UPDATE tasks SET status=?,approved=?,finished_at=? WHERE id=?",
                     (status, approve, None if approve else timestamp(), task["id"]))
        verb = "批准" if approve else "拒绝"
        msg = self._message(conn, task["thread_id"], "approved" if approve else "declined", actor,
                            f"已{verb}「{ACTION_LABELS[action]}」版本 {version}。", target=task["target"],
                            task=task["id"], details={"action": action, "version": version, "approve": approve})
        if not approve:
            self._advance_discussion(conn, task, "failed", "决策已拒绝", msg)
        return {"id": msg, "status": status}

    def _task_event_actors(self, conn, actor, task_row):
        actors = {self.owner_id, actor, task_row["actor"], task_row["target"], task_row["acceptor_id"]}
        scope = task_row["scope"] if "scope" in task_row.keys() else None
        if scope:
            for cid, ident in tuple(self.identities.items()):
                if not ident.get("coordinator") or scope not in ident.get("scopes", ()):
                    continue
                if is_archived(ident):
                    continue
                actors.add(cid)
        actors.discard(None)
        actors.discard("")
        return sorted(actors)

    def _cancel(self, conn, actor, task, data):
        if data.keys() - {"reason", "key"}:
            raise Fault(400, "取消任务请求包含未知字段")
        if actor not in {self.owner_id, task["actor"]} and not self._is_coordinator(actor):
            raise Fault(403, "仅机主、任务发起者或授权统筹官可取消任务")
        reason = string(data, "reason", required=False, limit=1000)
        if task["status"] == "cancelled":
            return {
                "ok": True,
                "id": task["id"],
                "task_id": task["id"],
                "status": "cancelled",
                "already_cancelled": True,
                "task": self._public_task(task, actor),
            }
        if task["status"] not in CANCELLABLE:
            raise Fault(409, f"任务已处于终态（{task['status']}），无法取消")

        now = timestamp()
        prev_status = task["status"]
        conn.execute(
            "UPDATE tasks SET status='cancelled',lease=NULL,lease_end=NULL,recovery_required=0,finished_at=? WHERE id=?",
            (now, task["id"]),
        )
        step = conn.execute("SELECT root_id FROM discussion_steps WHERE task_id=?", (task["id"],)).fetchone()
        if step is not None:
            for pending in conn.execute(
                "SELECT t.id FROM tasks t JOIN discussion_steps s ON t.id=s.task_id "
                "WHERE s.root_id=? AND t.id<>? AND t.status IN ('queued','waiting_peer')",
                (step["root_id"], task["id"]),
            ).fetchall():
                conn.execute(
                    "UPDATE tasks SET status='cancelled',lease=NULL,lease_end=NULL,recovery_required=0,finished_at=? WHERE id=?",
                    (now, pending["id"]),
                )
        details = {
            "action": "cancel",
            "previous_status": prev_status,
            "cancelled_by": actor,
        }
        if reason:
            details["reason"] = reason
        msg = self._message(
            conn,
            task["thread_id"],
            "cancelled",
            actor,
            reason or "任务已取消。",
            target=task["target"],
            task=task["id"],
            details=details,
        )

        updated = conn.execute(
            "SELECT t.*, p.scope FROM tasks t JOIN threads p ON p.id=t.thread_id WHERE t.id=?",
            (task["id"],),
        ).fetchone()
        sse_actors = self._task_event_actors(conn, actor, updated)
        if hasattr(self, "_tx_local"):
            ev_list = getattr(self._tx_local, "events", [])
            ev_list.append((
                "task.updated",
                {
                    "task_id": task["id"],
                    "thread_id": task["thread_id"],
                    "actor": actor,
                    "target": task["target"],
                    "action": "cancel",
                    "previous_status": prev_status,
                    "status": "cancelled",
                    "cancelled_in_flight": prev_status in ACTIVE,
                },
                sse_actors,
            ))
            if prev_status in ACTIVE:
                ev_list.append((
                    "task.cancelled",
                    {
                        "task_id": task["id"],
                        "thread_id": task["thread_id"],
                        "actor": actor,
                        "target": task["target"],
                        "previous_status": prev_status,
                        "status": "cancelled",
                        "reason": reason or "任务已取消。",
                    },
                    sse_actors,
                ))
        return {
            "ok": True,
            "id": task["id"],
            "task_id": task["id"],
            "message_id": msg,
            "status": "cancelled",
            "already_cancelled": False,
            "cancelled_in_flight": prev_status in ACTIVE,
            "task": self._public_task(updated, actor),
        }

    def _retry(self, conn, actor, task, data):
        if data.keys() - {"target", "note", "reason", "key"}:
            raise Fault(400, "重试任务请求包含未知字段")
        identity = self._identity(actor)
        if actor not in {self.owner_id, task["actor"]} and not self._is_coordinator(actor):
            raise Fault(403, "仅机主、任务发起者或授权统筹官可重试任务")
        if identity.get("role") == "agent" and not self._is_coordinator(actor):
            if not identity.get("can_initiate"):
                raise Fault(403, "该身份的派单权（can_initiate）已收回，无法重试任务")
        target_override = string(data, "target", required=False, limit=128) or None
        note = string(data, "note", required=False, limit=1000) or string(data, "reason", required=False, limit=1000)
        now_epoch = time.time()
        lease_elapsed = (task["status"] in ACTIVE) and ((task["lease_end"] or 0) <= now_epoch)
        if task["status"] not in {"failed", "cancelled"} and not lease_elapsed:
            raise Fault(409, f"仅失败、已取消或租约过期的任务支持重试，当前状态为 {task['status']}")

        # Business-level idempotency: if an active or already-succeeded retry exists for the same target, return it.
        retry_msgs = conn.execute(
            "SELECT task_id, details FROM messages WHERE thread_id=? AND kind='dispatch' "
            "AND task_id IS NOT NULL ORDER BY rowid DESC LIMIT 64",
            (task["thread_id"],),
        ).fetchall()
        for rm in retry_msgs:
            try:
                det = json.loads(rm["details"] or "{}")
            except ValueError:
                det = {}
            if isinstance(det, dict) and det.get("retry_of") == task["id"]:
                cand = conn.execute(
                    "SELECT t.*, p.scope FROM tasks t JOIN threads p ON p.id=t.thread_id WHERE t.id=?",
                    (rm["task_id"],),
                ).fetchone()
                if cand is not None and cand["status"] in {"queued", "decision", "accepted", "running", "clarification", "succeeded"}:
                    if cand["status"] not in ACTIVE or (cand["lease_end"] or 0) > now_epoch:
                        if target_override is None or cand["target"] == target_override:
                            pub = self._public_task(cand, actor)
                            pub["retry_of"] = task["id"]
                            out = {
                                "ok": True,
                                "id": cand["id"],
                                "task_id": cand["id"],
                                "retry_of": task["id"],
                                "status": cand["status"],
                                "already_retried": True,
                                "task": pub,
                            }
                            if cand["status"] == "succeeded":
                                out["already_succeeded"] = True
                            return out

        target = target_override or task["target"]
        self._recipient(conn, target, task["scope"], agent_only=True)
        if self.identities[target].get("external_task_only"):
            raise Fault(403, "此成员只受托处理原问题，新问题需要另行委托")

        count = conn.execute("SELECT count(*) FROM tasks WHERE thread_id=?", (task["thread_id"],)).fetchone()[0]
        if count >= self._effective_max_tasks(actor):
            raise Fault(409, "本帖已达到任务数上限")

        now = timestamp()
        if lease_elapsed:
            conn.execute(
                "UPDATE tasks SET status='failed',lease=NULL,lease_end=NULL,recovery_required=0,finished_at=? WHERE id=?",
                (now, task["id"]),
            )
            self._message(
                conn,
                task["thread_id"],
                "failed",
                actor,
                "任务租约已过期，已转入重试。",
                target=task["target"],
                task=task["id"],
                details={"action": "retry_expire_previous", "retried_by": actor},
            )

        acceptor_id = task["acceptor_id"]
        if acceptor_id == target:
            acceptor_id = None
        new_status = "queued" if task["action"] in READONLY_ACTIONS else "decision"
        new_task_id = uid()
        conn.execute(
            "INSERT INTO tasks(id,thread_id,actor,target,goal,hint,context,acceptance,action,version,depth,"
            "parent_id,status,enqueued_at,acceptor_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                new_task_id,
                task["thread_id"],
                actor,
                target,
                task["goal"],
                task["hint"],
                task["context"],
                task["acceptance"],
                task["action"],
                task["version"],
                task["depth"],
                task["parent_id"],
                new_status,
                now,
                acceptor_id,
            ),
        )
        msg_details = {
            "action": "retry",
            "retry_of": task["id"],
            "retried_by": actor,
        }
        if note:
            msg_details["note"] = note
        msg = self._message(
            conn,
            task["thread_id"],
            "dispatch",
            actor,
            task["goal"],
            target=target,
            task=new_task_id,
            parent=task["parent_id"],
            details=msg_details,
        )
        if new_status == "decision":
            self._message(
                conn,
                task["thread_id"],
                "decision",
                "relay",
                self._decision_text(task["action"], task["version"]),
                target=self.owner_id,
                task=new_task_id,
                details={"action": task["action"], "version": task["version"], "retry_of": task["id"]},
            )
        new_row = conn.execute(
            "SELECT t.*, p.scope FROM tasks t JOIN threads p ON p.id=t.thread_id WHERE t.id=?",
            (new_task_id,),
        ).fetchone()
        pub_new = self._public_task(new_row, actor)
        pub_new["retry_of"] = task["id"]
        sse_actors = self._task_event_actors(conn, actor, new_row)
        if hasattr(self, "_tx_local"):
            getattr(self._tx_local, "events", []).append((
                "task.updated",
                {
                    "task_id": new_task_id,
                    "thread_id": task["thread_id"],
                    "actor": actor,
                    "target": target,
                    "action": "retry",
                    "retry_of": task["id"],
                    "status": new_status,
                },
                sse_actors,
            ))
        return {
            "ok": True,
            "id": new_task_id,
            "task_id": new_task_id,
            "retry_of": task["id"],
            "message_id": msg,
            "status": new_status,
            "already_retried": False,
            "task": pub_new,
        }

    def cancel_task(self, task_id, actor, *, reason="", key=None):
        """Idempotently cancel a non-terminal task with audit message and `task.updated` SSE."""
        payload = {}
        if reason:
            payload["reason"] = reason
        if key is not None:
            payload["key"] = key
        return self.handle(actor, "POST", f"/api/tasks/{task_id}/cancel", payload)

    def retry_task(self, task_id, actor, *, target=None, note="", key=None):
        """Idempotently retry a failed, cancelled, or lease-elapsed task with `retry_of` lineage."""
        payload = {}
        if target:
            payload["target"] = target
        if note:
            payload["note"] = note
        if key is not None:
            payload["key"] = key
        return self.handle(actor, "POST", f"/api/tasks/{task_id}/retry", payload)

    def _handle(self, conn, actor, method, parts, data, ingress):
        match method, parts:
            case "GET", ["api", "dispatch"]:
                from .personal_dispatch import worklist
                result = worklist(self, conn, actor)
                scopes = self._identity(actor)["scopes"]
                slots = ",".join("?" for _ in scopes) or "NULL"
                open_where = (
                    f" FROM tasks t JOIN threads p ON t.thread_id=p.id WHERE p.scope IN ({slots}) "
                    "AND t.status NOT IN ('failed','succeeded','cancelled','revoked','revoked_in_flight')"
                )
                result["total"] = conn.execute("SELECT count(*)" + open_where, scopes).fetchone()[0]
                open_rows = conn.execute(
                    """SELECT t.id,t.thread_id,p.title AS thread_title,p.scope,t.actor,t.target,t.goal,
                       t.status,t.approved,t.lease_end,t.acceptor_id,t.acceptance_status,t.accepted_by,
                       t.accepted_at,t.acceptance_note,coalesce((SELECT max(m.at) FROM messages m WHERE m.task_id=t.id),
                       t.enqueued_at) AS updated_at""" + open_where + " ORDER BY updated_at DESC,t.rowid DESC LIMIT 50",
                    scopes,
                )
                result["tasks"] = [self._public_task(row, actor) for row in open_rows]
                pending_rows = conn.execute(
                    f"""SELECT t.id,t.thread_id,p.title AS thread_title,p.scope,t.actor,t.target,t.goal,
                       t.status,t.approved,t.lease_end,t.finished_at,t.acceptor_id,t.acceptance_status,
                       t.accepted_by,t.accepted_at,t.acceptance_note
                       FROM tasks t JOIN threads p ON t.thread_id=p.id
                       WHERE p.scope IN ({slots}) AND t.status='succeeded' AND t.acceptance_status='pending'
                       ORDER BY t.finished_at DESC,t.rowid DESC LIMIT 50""",
                    scopes,
                )
                result["pending_acceptance"] = [self._public_task(row, actor) for row in pending_rows]
                return result
            case "POST", ["api", "dispatch"]:
                from .personal_dispatch import dispatch
                clean = {k: v for k, v in data.items() if k != "acceptor_id"}
                acceptor_raw = data.get("acceptor_id")
                result = dispatch(self, conn, actor, clean)
                if acceptor_raw not in (None, ""):
                    thread = self._thread(conn, actor, result["thread_id"])
                    acceptor_id = self._validate_acceptor(conn, thread, string(clean, "target", limit=128), acceptor_raw)
                    conn.execute("UPDATE tasks SET acceptor_id=? WHERE id=?", (acceptor_id, result["id"]))
                    result = {**result, "acceptor_id": acceptor_id}
                return result
            case "GET", ["api", "activity"]:
                from .activity import page
                return page(conn, self._identity(actor), actor, data, self.owner_id)
            case "GET", ["api", "threads"]:
                identity = self._identity(actor)
                if self.is_collaborator(actor):
                    return {"threads": []}
                binding = identity.get("bound_task")
                if binding:
                    row = self._thread(conn, actor, binding["thread_id"])
                    return {"threads": [self._thread_summary(actor, row)]}
                scopes = identity["scopes"]
                if not scopes:
                    return {"threads": []}
                slots = ",".join("?" for _ in scopes)
                rows = conn.execute(f"SELECT * FROM threads WHERE scope IN ({slots}) "
                                    "ORDER BY updated_at DESC", tuple(scopes))
                return {"threads": [dict(row) for row in rows]}
            case "POST", ["api", "threads"]:
                return self._create_thread(conn, actor, data)
            case "GET", ["api", "threads", thread_id]:
                return self._read_thread(conn, actor, self._thread(conn, actor, thread_id))
            case "POST", ["api", "threads", thread_id, "messages"]:
                thread = self._thread(conn, actor, thread_id)
                parent = self._parent(conn, actor, thread_id, data)
                target = string(data, "target", required=False, limit=128) or None
                if target:
                    self._recipient(conn, target, thread["scope"])
                text = string(data, "text")
                from . import discussion_v36
                chain_meta = discussion_v36.resolve_message_chain_meta(
                    self, conn, thread_id, actor, text, target=target
                )
                msg = self._message(
                    conn, thread_id, "chat", actor, text, target=target,
                    parent=parent["id"] if parent else None,
                    task=parent["task_id"] if parent else None,
                    actor_node_id=chain_meta["actor_node_id"],
                    turn_chain_id=chain_meta["turn_chain_id"],
                    hop_count=chain_meta["hop_count"],
                )
                return {"id": msg}
            case "POST", ["api", "threads", thread_id, "tasks"]:
                return self._start_task(conn, actor, self._thread(conn, actor, thread_id), data)
            case "POST", ["api", "claim"]:
                return self._claim(conn, actor, ingress, data)
            case "GET", ["api", "tasks", task_id, "receipt"]:
                return self._read_receipt(conn, actor, self._task(conn, actor, task_id))
            case "POST", ["api", "tasks", task_id, operation]:
                task = self._task(conn, actor, task_id)
                if operation == "claim":
                    if task["target"] != actor:
                        raise Fault(403, "任务未分配给此身份")
                    return self._claim(conn, actor, ingress, data, task_id)
                if operation == "renew":
                    self._lease(actor, task, data)
                    end = time.time() + self.lease_seconds
                    conn.execute("UPDATE tasks SET lease_end=? WHERE id=?", (end, task_id))
                    return {"expires_at": timestamp(end), "lease_seconds": self.lease_seconds}
                if operation == "events":
                    return self._event(conn, actor, task, data, ingress)
                if operation == "followups":
                    return self._enable_followups(conn, actor, task, data)
                if operation == "clarify":
                    return self._clarify(conn, actor, task, data)
                if operation == "decision":
                    return self._decision(conn, actor, task, data)
                if operation == "accept":
                    return self._accept(conn, actor, task, data)
                if operation == "cancel":
                    return self._cancel(conn, actor, task, data)
                if operation == "retry":
                    return self._retry(conn, actor, task, data)
        raise Fault(404, "没有此接口")

    def _authorize_bound(self, conn, actor, identity, method, parts, data):
        binding = identity["bound_task"]
        if (identity["role"] != "agent" or not isinstance(binding, dict)
                or not all(isinstance(binding.get(k), str) and binding[k] for k in ("id", "thread_id"))):
            raise Fault(403, "联调身份绑定无效")
        if identity.get("external_task_only") and method == "POST" and (
                parts[-1] == "messages" or (parts[-1] == "events" and
                data.get("status") not in {"running", "succeeded", "failed", "clarification"})):
            raise Fault(403, "此邀请只授权领取指定问题和提交该任务的回执")
        match method, parts:
            case "POST", ["api", "claim"]:
                # Claim filters both IDs, target, scope and lease state in its transaction.
                if data.keys() - {"key", "instance"}:
                    raise Fault(400, "领取范围由联调身份确定")
                return
            case "GET", ["api", "threads"]:
                permitted = set()
            case "GET", ["api", "threads", thread_id] if thread_id == binding["thread_id"]:
                permitted = set()
            case "GET", ["api", "tasks", task_id, "receipt"] if task_id == binding["id"]:
                permitted = set()
            case "POST", ["api", "tasks", task_id, "claim"] if task_id == binding["id"]:
                permitted = {"key", "instance"}
            case "POST", ["api", "tasks", task_id, "renew"] if task_id == binding["id"]:
                permitted = {"lease", "key"}
            case "POST", ["api", "tasks", task_id, "events"] if task_id == binding["id"]:
                permitted = {"lease", "key", "status", "text", "details"}
                if data.get("status") == "followup":
                    permitted.add("reply_to")
                details = data.get("details", {})
                decision = data.get("status") == "decision"
                succeeded = data.get("status") == "succeeded"
                fields = (
                    BOUND_REPORT_FIELDS
                    | ({"action", "version"} if decision else set())
                    | (RECEIPT_PROOF_FIELDS if succeeded else set())
                )
                if not isinstance(details, dict) or details.keys() - fields:
                    raise Fault(400, "联调事件只能携带规定的报告字段")
                for key_name, value in details.items():
                    if key_name == "external_anchor":
                        if not isinstance(value, dict):
                            raise Fault(400, "联调事件只能携带规定的报告字段")
                    elif not isinstance(value, str):
                        raise Fault(400, "联调事件只能携带规定的报告字段")
                if decision and details.get("action", "inspect") not in {"inspect", "product"}:
                    raise Fault(403, "联调任务仅支持只读检查和结果核对")
            case "POST", ["api", "threads", thread_id, "messages"] if (
                    thread_id == binding["thread_id"] and data.get("target") == self.owner_id):
                permitted = {"target", "text", "key", "parent_id"}
            case _:
                raise Fault(403, "联调身份无权进行此操作")
        if data.keys() - permitted:
            raise Fault(400, "联调请求携带了未授权的字段")
        task = self._task(conn, actor, binding["id"])
        if task["thread_id"] != binding["thread_id"] or task["target"] != actor:
            raise Fault(403, "任务与联调身份绑定不符")
        if task["action"] not in {"inspect", "product"}:
            raise Fault(403, "联调身份只处理只读验收任务")
        if parts[-1] == "messages":
            self._parent(conn, actor, binding["thread_id"], data)

    def handle(self, actor_id, method, path, data=None, *, ingress=None, paired=None):
        identity = self._identity(actor_id)
        data = {} if data is None else data
        if not isinstance(data, dict):
            raise Fault(400, "请求需要 JSON 对象")
        if set(data) & {"actor", "sender", "agent_id", "role"}:
            raise Fault(400, "发送者由登录身份决定")
        if "ingress" in data or (isinstance(data.get("details"), dict) and "ingress" in data["details"]):
            raise Fault(400, "连接来源由中继记录")
        if ingress is not None and ingress not in ("relay-self", "lan-peer"):
            raise ValueError("Unexpected trusted ingress classification")
        parts = path.strip("/").split("/")
        if parts == ["api", "dispatch"] and (paired or identity.get("bound_task") or actor_id != self.owner_id):
            raise Fault(403, "仅机主可以使用个人调度台")
        is_optional_key_op = len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] in {"cancel", "retry"}
        has_explicit_key = "key" in data and data.get("key") not in (None, "")
        keyed = method == "POST" and parts[-1] not in {"claim", "renew"} and (not is_optional_key_op or has_explicit_key)
        self._tx_local.events = []
        self._tx_local.sync_ops = []
        result = None
        pending_events = []
        pending_sync_ops = []
        try:
            with closing(self._connect()) as conn, conn:
                if parts == ["api", "dispatch"] and getattr(self, "pair_database", None) and self.pair_database.is_file():
                    conn.execute("ATTACH DATABASE ? AS pairing", (str(self.pair_database),))
                if paired:
                    from . import peer_dialog
                    registry, grant = paired
                    peer_dialog.attach(conn, registry)
                conn.execute("BEGIN IMMEDIATE" if method == "POST" or paired else "BEGIN")
                self.require_grant(conn, actor_id, identity)
                if paired:
                    withdrawn = peer_dialog.guard_bound(self, conn, grant, method, path)
                    if withdrawn is not None:
                        result = withdrawn
                if result is None and "bound_task" in identity:
                    self._authorize_bound(conn, actor_id, identity, method, parts, data)
                if result is None and keyed:
                    # Scope revocation applies to retries as well as the original call.
                    if parts[:2] == ["api", "threads"]:
                        if len(parts) >= 3:
                            self._thread(conn, actor_id, parts[2])
                        elif len(parts) == 2:
                            self._scope(actor_id, string(data, "scope", limit=128))
                    if len(parts) >= 3 and parts[:2] == ["api", "tasks"]:
                        self._task(conn, actor_id, parts[2])
                    key = string(data, "key", limit=160)
                    # A committed event can be acknowledged again after the worker acquires a new lease.
                    body = as_json({k: v for k, v in data.items() if k not in {"lease", "key"}})
                    old = conn.execute("SELECT * FROM receipts WHERE actor=? AND key=?", (actor_id, key)).fetchone()
                    if old:
                        if parts == ["api", "dispatch"]:
                            from .personal_dispatch import check_order
                            check_order(self, conn, actor_id, {k: v for k, v in data.items() if k != "acceptor_id"})
                        if old["path"] != path or old["payload"] != body:
                            raise Fault(409, "此幂等键已经用于不同请求")
                        result = json.loads(old["result"])
                if result is None:
                    result = self._handle(conn, actor_id, method, parts, data, ingress)
                    if paired and parts[-1] == "claim" and result.get("task"):
                        conn.execute("""INSERT INTO paired_leases(task,admission) VALUES(?,?)
                            ON CONFLICT(task) DO UPDATE SET admission=excluded.admission""",
                                     (result["task"]["id"], grant["admission"]))
                    if keyed:
                        conn.execute("INSERT INTO receipts VALUES (?,?,?,?,?)",
                                     (actor_id, key, path, body, as_json(result)))
            pending_events = list(getattr(self._tx_local, "events", ()))
            pending_sync_ops = list(getattr(self._tx_local, "sync_ops", ()))
        finally:
            self._tx_local.events = []
            self._tx_local.sync_ops = None
        if pending_sync_ops:
            self._dispatch_sync_ops(pending_sync_ops)
        if pending_events:
            self._emit_pending_events(pending_events)
        return result
