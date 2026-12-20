"""ntfs3-safe SQLite Session, Long-Term Memory, and Coordination Run storage for Saber Native-Lite."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import itertools
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any
import unicodedata
import uuid

try:
    from typing import override  # Python 3.12+
except ImportError:  # pragma: no cover
    try:
        from typing_extensions import override
    except ImportError:
        def override(func):  # type: ignore[misc]
            return func

HAS_GOOGLE_ADK: bool = False


class AlreadyExistsError(RuntimeError):
    """Raised when creating a session that already exists."""


class SessionNotFoundError(KeyError):
    """Raised when referencing a session that does not exist."""


class State:
    APP_PREFIX = "app:"
    USER_PREFIX = "user:"
    TEMP_PREFIX = "temp:"


class _FallbackSessionUtil:
    @staticmethod
    def extract_state_delta(state: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
        app: dict[str, Any] = {}
        user: dict[str, Any] = {}
        session: dict[str, Any] = {}
        for key, val in (state or {}).items():
            k = str(key)
            if k.startswith(State.APP_PREFIX):
                app[k[len(State.APP_PREFIX) :]] = val
            elif k.startswith(State.USER_PREFIX):
                user[k[len(State.USER_PREFIX) :]] = val
            elif k.startswith(State.TEMP_PREFIX):
                continue
            else:
                session[k] = val
        return {"app": app, "user": user, "session": session}


_session_util = _FallbackSessionUtil()


@dataclass
class _LitePart:
    text: str | None = None
    thought: bool = False

    @classmethod
    def from_text(cls, *, text: str) -> "_LitePart":
        return cls(text=text)


@dataclass
class _LiteContent:
    role: str = "user"
    parts: list[_LitePart] = field(default_factory=list)


class _LiteGenaiTypes:
    Part = _LitePart
    Content = _LiteContent


types = _LiteGenaiTypes()


@dataclass
class _LiteEventActions:
    state_delta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Event:
    author: str = "user"
    content: _LiteContent | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    timestamp: float = field(default_factory=time.time)
    actions: _LiteEventActions = field(default_factory=_LiteEventActions)
    partial: bool = False

    def model_dump_json(self) -> str:
        payload: dict[str, Any] = {
            "id": self.id,
            "author": self.author,
            "timestamp": float(self.timestamp),
            "partial": bool(self.partial),
            "actions": {"state_delta": dict(self.actions.state_delta) if self.actions else {}},
            "content": None,
        }
        if self.content is not None:
            payload["content"] = {
                "role": self.content.role,
                "parts": [
                    {"text": p.text, "thought": bool(getattr(p, "thought", False))}
                    for p in (self.content.parts or [])
                ],
            }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)

    @classmethod
    def model_validate_json(cls, raw: str | bytes) -> "Event":
        data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
        content_raw = data.get("content")
        content_obj: _LiteContent | None = None
        if isinstance(content_raw, dict):
            parts = [
                _LitePart(text=p.get("text"), thought=bool(p.get("thought", False)))
                for p in (content_raw.get("parts") or [])
                if isinstance(p, dict)
            ]
            content_obj = _LiteContent(role=str(content_raw.get("role") or "user"), parts=parts)
        actions_raw = data.get("actions") if isinstance(data.get("actions"), dict) else {}
        state_delta = actions_raw.get("state_delta") if isinstance(actions_raw.get("state_delta"), dict) else {}
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:16]),
            author=str(data.get("author") or "user"),
            timestamp=float(data.get("timestamp") or time.time()),
            content=content_obj,
            actions=_LiteEventActions(state_delta=dict(state_delta)),
            partial=bool(data.get("partial", False)),
        )


@dataclass
class GetSessionConfig:
    num_recent_events: int | None = None
    after_timestamp: float | None = None


@dataclass
class Session:
    id: str
    app_name: str
    user_id: str
    state: dict[str, Any] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)
    last_update_time: float = field(default_factory=time.time)


@dataclass
class ListSessionsResponse:
    sessions: list[Session] = field(default_factory=list)


@dataclass
class MemoryEntry:
    content: _LiteContent | None = None
    id: str | None = None
    author: str | None = None
    timestamp: str | None = None
    custom_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class SearchMemoryResponse:
    memories: list[MemoryEntry] = field(default_factory=list)


class BaseSessionService:
    async def append_event(self, session: Session, event: Event) -> Event:
        if getattr(event, "partial", False):
            return event
        if event.actions and event.actions.state_delta:
            for key, val in event.actions.state_delta.items():
                if not str(key).startswith(State.TEMP_PREFIX):
                    session.state[str(key)] = val
        session.events.append(event)
        return event


class BaseMemoryService:
    pass

from desk.sqlite_compat import configure_connection
from .core_memory import (
    CoreMemoryStore,
    ensure_memory_schema,
    extract_tokens as _core_extract_tokens,
    get_shared_db_lock,
    is_cjk as _core_is_cjk,
    is_latin as _core_is_latin,
    score_text_match as _core_score_text_match,
)

RUN_STATUSES = frozenset({
    "draft",
    "active",
    "waiting_agents",
    "verifying",
    "arbitrated",
    "awaiting_human_gate",
    "completed",
    "revoked",
    "failed",
})

ACTIVE_RUN_STATUSES = frozenset({
    "draft",
    "active",
    "waiting_agents",
    "verifying",
    "awaiting_human_gate",
})

VALID_MEMORY_CATEGORIES = frozenset({
    "preference",
    "project",
    "ruling",
    "charter",
    "experience",
    "session",
})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:16]
    return f"{prefix}_{raw}" if prefix else raw


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _is_latin(ch: str) -> bool:
    return _core_is_latin(ch)


def _is_cjk(ch: str) -> bool:
    return _core_is_cjk(ch)


def _extract_tokens(text: str) -> set[str]:
    """Extract Latin words, script-split tokens, and CJK bigrams/chars for bilingual memory search."""
    return _core_extract_tokens(text)


def _score_text_match(query: str, content: str, category: str = "") -> float:
    return _core_score_text_match(query, content, category)


class _SqliteBase:
    """Shared ntfs3-safe SQLite connection & locking base."""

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
                    self._create_tables(conn)
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def _create_tables(self, conn: sqlite3.Connection) -> None:  # pragma: no cover - overridden
        raise NotImplementedError


class AvalonSqliteSessionService(_SqliteBase, BaseSessionService):
    """ADK 2.16.0 compliant SQLite SessionService with ntfs3-safe journal_mode handling."""

    def __init__(self, db_path: str | Path) -> None:
        super().__init__(db_path)

    def _create_tables(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saber_sessions (
                app_name TEXT NOT NULL,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                state_json TEXT NOT NULL DEFAULT '{}',
                last_update_time REAL NOT NULL,
                PRIMARY KEY (app_name, user_id, session_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saber_session_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                app_name TEXT NOT NULL,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                timestamp REAL NOT NULL,
                event_json TEXT NOT NULL,
                UNIQUE (app_name, user_id, session_id, event_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_saber_session_events_lookup
            ON saber_session_events(app_name, user_id, session_id, seq)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saber_app_state (
                app_name TEXT PRIMARY KEY,
                state_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saber_user_state (
                app_name TEXT NOT NULL,
                user_id TEXT NOT NULL,
                state_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (app_name, user_id)
            )
            """
        )

    def _load_app_state(self, conn: sqlite3.Connection, app_name: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT state_json FROM saber_app_state WHERE app_name=?",
            (app_name,),
        ).fetchone()
        return dict(_json_loads(row["state_json"], {})) if row else {}

    def _save_app_state(
        self, conn: sqlite3.Connection, app_name: str, delta: dict[str, Any]
    ) -> None:
        if not delta:
            return
        current = self._load_app_state(conn, app_name)
        current.update(delta)
        conn.execute(
            """
            INSERT INTO saber_app_state(app_name, state_json) VALUES (?, ?)
            ON CONFLICT(app_name) DO UPDATE SET state_json=excluded.state_json
            """,
            (app_name, _json_dumps(current)),
        )

    def _load_user_state(
        self, conn: sqlite3.Connection, app_name: str, user_id: str
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT state_json FROM saber_user_state WHERE app_name=? AND user_id=?",
            (app_name, user_id),
        ).fetchone()
        return dict(_json_loads(row["state_json"], {})) if row else {}

    def _save_user_state(
        self,
        conn: sqlite3.Connection,
        app_name: str,
        user_id: str,
        delta: dict[str, Any],
    ) -> None:
        if not delta:
            return
        current = self._load_user_state(conn, app_name, user_id)
        current.update(delta)
        conn.execute(
            """
            INSERT INTO saber_user_state(app_name, user_id, state_json) VALUES (?, ?, ?)
            ON CONFLICT(app_name, user_id) DO UPDATE SET state_json=excluded.state_json
            """,
            (app_name, user_id, _json_dumps(current)),
        )

    def _merge_scoped_state(
        self,
        conn: sqlite3.Connection,
        app_name: str,
        user_id: str,
        session_state: dict[str, Any],
    ) -> dict[str, Any]:
        merged = dict(session_state)
        for k, v in self._load_app_state(conn, app_name).items():
            merged[State.APP_PREFIX + k] = v
        for k, v in self._load_user_state(conn, app_name, user_id).items():
            merged[State.USER_PREFIX + k] = v
        return merged

    @override
    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> Session:
        clean_sid = session_id.strip() if session_id else None
        sid = clean_sid or str(uuid.uuid4())
        deltas = _session_util.extract_state_delta(state or {})
        app_delta = dict(deltas["app"])
        user_delta = dict(deltas["user"])
        session_state = dict(deltas["session"])
        now = time.time()

        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing = conn.execute(
                        "SELECT 1 FROM saber_sessions WHERE app_name=? AND user_id=? AND session_id=?",
                        (app_name, user_id, sid),
                    ).fetchone()
                    if existing is not None:
                        conn.execute("ROLLBACK")
                        raise AlreadyExistsError(f"Session with id {sid} already exists.")
                    self._save_app_state(conn, app_name, app_delta)
                    self._save_user_state(conn, app_name, user_id, user_delta)
                    conn.execute(
                        """
                        INSERT INTO saber_sessions(app_name, user_id, session_id, state_json, last_update_time)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (app_name, user_id, sid, _json_dumps(session_state), now),
                    )
                    merged_state = self._merge_scoped_state(conn, app_name, user_id, session_state)
                    conn.execute("COMMIT")
                except AlreadyExistsError:
                    raise
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

        return Session(
            id=sid,
            app_name=app_name,
            user_id=user_id,
            state=merged_state,
            events=[],
            last_update_time=now,
        )

    @override
    async def get_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        config: GetSessionConfig | None = None,
    ) -> Session | None:
        sid = session_id.strip() if session_id else session_id
        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    """
                    SELECT state_json, last_update_time
                    FROM saber_sessions
                    WHERE app_name=? AND user_id=? AND session_id=?
                    """,
                    (app_name, user_id, sid),
                ).fetchone()
                if row is None:
                    return None
                session_state = dict(_json_loads(row["state_json"], {}))
                merged_state = self._merge_scoped_state(conn, app_name, user_id, session_state)
                event_rows = conn.execute(
                    """
                    SELECT event_json, timestamp
                    FROM saber_session_events
                    WHERE app_name=? AND user_id=? AND session_id=?
                    ORDER BY seq ASC
                    """,
                    (app_name, user_id, sid),
                ).fetchall()

        events = [Event.model_validate_json(r["event_json"]) for r in event_rows]
        if config is not None:
            if config.after_timestamp is not None:
                events = [e for e in events if e.timestamp >= config.after_timestamp]
            if config.num_recent_events is not None:
                if config.num_recent_events == 0:
                    events = []
                else:
                    events = events[-config.num_recent_events :]

        return Session(
            id=sid,
            app_name=app_name,
            user_id=user_id,
            state=merged_state,
            events=events,
            last_update_time=float(row["last_update_time"]),
        )

    @override
    async def list_sessions(
        self, *, app_name: str, user_id: str | None = None
    ) -> ListSessionsResponse:
        with self._lock:
            with closing(self._connect()) as conn:
                if user_id is None:
                    rows = conn.execute(
                        """
                        SELECT user_id, session_id, state_json, last_update_time
                        FROM saber_sessions
                        WHERE app_name=?
                        ORDER BY last_update_time ASC, user_id ASC, session_id ASC
                        """,
                        (app_name,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT user_id, session_id, state_json, last_update_time
                        FROM saber_sessions
                        WHERE app_name=? AND user_id=?
                        ORDER BY last_update_time ASC, session_id ASC
                        """,
                        (app_name, user_id),
                    ).fetchall()
                sessions: list[Session] = []
                for row in rows:
                    session_state = dict(_json_loads(row["state_json"], {}))
                    merged = self._merge_scoped_state(
                        conn, app_name, row["user_id"], session_state
                    )
                    sessions.append(
                        Session(
                            id=row["session_id"],
                            app_name=app_name,
                            user_id=row["user_id"],
                            state=merged,
                            events=[],
                            last_update_time=float(row["last_update_time"]),
                        )
                    )
        return ListSessionsResponse(sessions=sessions)

    @override
    async def delete_session(
        self, *, app_name: str, user_id: str, session_id: str
    ) -> None:
        sid = session_id.strip() if session_id else session_id
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "DELETE FROM saber_session_events WHERE app_name=? AND user_id=? AND session_id=?",
                        (app_name, user_id, sid),
                    )
                    conn.execute(
                        "DELETE FROM saber_sessions WHERE app_name=? AND user_id=? AND session_id=?",
                        (app_name, user_id, sid),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    @override
    async def get_user_state(
        self, *, app_name: str, user_id: str
    ) -> dict[str, Any]:
        with self._lock:
            with closing(self._connect()) as conn:
                return self._load_user_state(conn, app_name, user_id)

    @override
    async def append_event(self, session: Session, event: Event) -> Event:
        if event.partial:
            return event

        app_name = session.app_name
        user_id = session.user_id
        session_id = session.id

        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT state_json FROM saber_sessions WHERE app_name=? AND user_id=? AND session_id=?",
                    (app_name, user_id, session_id),
                ).fetchone()
                if row is None:
                    raise SessionNotFoundError(f"Session {session_id} not found.")

                existing_ev = conn.execute(
                    """
                    SELECT event_json FROM saber_session_events
                    WHERE app_name=? AND user_id=? AND session_id=? AND event_id=?
                    """,
                    (app_name, user_id, session_id, event.id),
                ).fetchone()
                if existing_ev is not None:
                    return event

        # Update in-memory session via ADK BaseSessionService (handles temp: state trimming cleanly).
        event = await super().append_event(session=session, event=event)
        session.last_update_time = float(event.timestamp)
        serialized_event = event.model_dump_json()

        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT state_json FROM saber_sessions WHERE app_name=? AND user_id=? AND session_id=?",
                        (app_name, user_id, session_id),
                    ).fetchone()
                    if row is None:
                        conn.execute("ROLLBACK")
                        raise SessionNotFoundError(f"Session {session_id} not found.")

                    stored_session_state = dict(_json_loads(row["state_json"], {}))
                    if event.actions and event.actions.state_delta:
                        deltas = _session_util.extract_state_delta(event.actions.state_delta)
                        self._save_app_state(conn, app_name, deltas["app"])
                        self._save_user_state(conn, app_name, user_id, deltas["user"])
                        if deltas["session"]:
                            stored_session_state.update(deltas["session"])

                    conn.execute(
                        """
                        UPDATE saber_sessions
                        SET state_json=?, last_update_time=?
                        WHERE app_name=? AND user_id=? AND session_id=?
                        """,
                        (
                            _json_dumps(stored_session_state),
                            float(event.timestamp),
                            app_name,
                            user_id,
                            session_id,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO saber_session_events
                            (app_name, user_id, session_id, event_id, timestamp, event_json)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            app_name,
                            user_id,
                            session_id,
                            event.id,
                            float(event.timestamp),
                            serialized_event,
                        ),
                    )
                    conn.execute("COMMIT")
                except SessionNotFoundError:
                    raise
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

        return event

    @override
    async def flush(self) -> None:
        return None

    @override
    async def flush_session(
        self, *, app_name: str, user_id: str, session_id: str
    ) -> None:
        del app_name, user_id, session_id
        return None


class AvalonSqliteMemoryService(_SqliteBase, BaseMemoryService):
    """Long-term personal memory service backed by ntfs3-safe SQLite (`saber_memories` + CoreMemoryStore FTS5)."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        default_app_name: str = "avalon_saber",
        default_user_id: str = "owner",
        core_memory: CoreMemoryStore | None = None,
        default_blocks: Mapping[str, str] | None = None,
        disable_fts5: bool = False,
    ) -> None:
        self.default_app_name = default_app_name
        self.default_user_id = default_user_id
        super().__init__(db_path)
        self.core_memory: CoreMemoryStore = core_memory or CoreMemoryStore(
            db_path,
            default_app_name=default_app_name,
            default_user_id=default_user_id,
            default_blocks=default_blocks,
            disable_fts5=disable_fts5,
        )

    @property
    def fts5_enabled(self) -> bool:
        return bool(self.core_memory.fts5_enabled)

    def get_core_blocks(self) -> dict[str, dict[str, Any]]:
        return self.core_memory.get_blocks()

    def update_core_block(
        self, block_key: str, content: str, *, updated_by: str = "owner"
    ) -> dict[str, Any]:
        return self.core_memory.update_block(block_key, content, updated_by=updated_by)

    def render_core_memory_prompt(self, *, max_total_chars: int = 3200) -> str:
        return self.core_memory.render_prompt_block(max_total_chars=max_total_chars)

    def compact_old_memories(
        self,
        *,
        max_keep: int = 200,
        app_name: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        return self.core_memory.compact_old_memories(
            max_keep=max_keep,
            app_name=app_name or self.default_app_name,
            user_id=user_id or self.default_user_id,
        )

    def _create_tables(self, conn: sqlite3.Connection) -> None:
        ensure_memory_schema(conn)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return CoreMemoryStore._memory_row_to_dict(row)

    def remember(
        self,
        content: str,
        *,
        category: str = "experience",
        memory_tier: str | None = None,
        importance: float | None = None,
        pinned: bool = False,
        subject_key: str = "",
        supersedes_memory_id: str = "",
        valid_from: str = "",
        app_name: str | None = None,
        user_id: str | None = None,
        source_run_id: str = "",
        metadata: Mapping[str, Any] | None = None,
        memory_id: str | None = None,
        deduplicate: bool = True,
    ) -> dict[str, Any]:
        cat = str(category or "experience").strip().lower()
        if cat not in VALID_MEMORY_CATEGORIES:
            cat = "experience"
        return self.core_memory.store_memory(
            content,
            category=cat,
            memory_tier=memory_tier,
            importance=importance,
            pinned=pinned,
            subject_key=subject_key,
            supersedes_memory_id=supersedes_memory_id,
            valid_from=valid_from,
            app_name=app_name or self.default_app_name,
            user_id=user_id or self.default_user_id,
            source_run_id=source_run_id,
            metadata=metadata,
            memory_id=memory_id,
            deduplicate=deduplicate,
        )

    def supersede_memory(
        self,
        old_memory_id: str,
        new_content: str,
        *,
        category: str | None = None,
        memory_tier: str | None = None,
        importance: float | None = None,
        pinned: bool | None = None,
        subject_key: str = "",
        app_name: str | None = None,
        user_id: str | None = None,
        source_run_id: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.core_memory.supersede_memory(
            old_memory_id,
            new_content,
            category=category,
            memory_tier=memory_tier,
            importance=importance,
            pinned=pinned,
            subject_key=subject_key,
            app_name=app_name or self.default_app_name,
            user_id=user_id or self.default_user_id,
            source_run_id=source_run_id,
            metadata=metadata,
        )

    def get_memory_lineage(
        self,
        *,
        subject_key: str = "",
        memory_id: str = "",
        app_name: str | None = None,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.core_memory.get_memory_lineage(
            subject_key=subject_key,
            memory_id=memory_id,
            app_name=app_name or self.default_app_name,
            user_id=user_id or self.default_user_id,
        )

    def set_working_memory(self, key: str, content: str, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("app_name", self.default_app_name)
        kwargs.setdefault("user_id", self.default_user_id)
        return self.core_memory.set_working_memory(key, content, **kwargs)

    def get_working_memory(self, **kwargs: Any) -> list[dict[str, Any]]:
        kwargs.setdefault("app_name", self.default_app_name)
        kwargs.setdefault("user_id", self.default_user_id)
        return self.core_memory.get_working_memory(**kwargs)

    def clear_working_memory(self, **kwargs: Any) -> int:
        kwargs.setdefault("app_name", self.default_app_name)
        kwargs.setdefault("user_id", self.default_user_id)
        return self.core_memory.clear_working_memory(**kwargs)

    def export_memory_ops(self, **kwargs: Any) -> list[dict[str, Any]]:
        kwargs.setdefault("app_name", self.default_app_name)
        kwargs.setdefault("user_id", self.default_user_id)
        return self.core_memory.export_memory_ops(**kwargs)

    def apply_remote_memory_op(
        self,
        op: Mapping[str, Any],
        *,
        caller_tier: str = "owner_self",
        source_node_id: str = "",
    ) -> dict[str, Any]:
        return self.core_memory.apply_remote_memory_op(
            op,
            caller_tier=caller_tier,
            source_node_id=source_node_id,
        )

    def list_memories(
        self,
        *,
        app_name: str | None = None,
        user_id: str | None = None,
        query: str = "",
        category: str = "",
        memory_tier: str = "",
        include_superseded: bool = False,
        record_access: bool = True,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        app = str(app_name or self.default_app_name).strip()
        uid = str(user_id or self.default_user_id).strip()
        lim = max(1, min(int(limit or 40), 200))
        return self.core_memory.search_memories(
            query=query,
            app_name=app,
            user_id=uid,
            category=category,
            memory_tier=memory_tier,
            include_superseded=include_superseded,
            record_access=record_access,
            limit=lim,
        )

    def count_memories(
        self,
        *,
        app_name: str | None = None,
        user_id: str | None = None,
        include_superseded: bool = False,
    ) -> int:
        app = str(app_name or self.default_app_name).strip()
        uid = str(user_id or self.default_user_id).strip()
        sup_clause = "" if include_superseded else " AND superseded_by='' AND valid_until=''"
        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM saber_memories WHERE app_name=? AND user_id=?{sup_clause}",
                    (app, uid),
                ).fetchone()
        return int(row["cnt"]) if row else 0

    def delete_memory_sync(
        self,
        memory_id: str,
        *,
        app_name: str | None = None,
        user_id: str | None = None,
    ) -> bool:
        return self.core_memory.delete_memory(
            memory_id,
            app_name=app_name or self.default_app_name,
            user_id=user_id or self.default_user_id,
        )

    def clear_memories(
        self, *, app_name: str | None = None, user_id: str | None = None
    ) -> int:
        app = str(app_name or self.default_app_name).strip()
        uid = str(user_id or self.default_user_id).strip()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        "DELETE FROM saber_memories WHERE app_name=? AND user_id=?",
                        (app, uid),
                    )
                    self.core_memory.clear_indexed_memories(app_name=app, user_id=uid, conn=conn)
                    conn.execute("COMMIT")
                    return int(cur.rowcount)
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    @override
    async def add_session_to_memory(self, session: Session) -> None:
        await self.add_events_to_memory(
            app_name=session.app_name,
            user_id=session.user_id,
            events=session.events,
            session_id=session.id,
        )

    @override
    async def add_events_to_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        events: Sequence[Event],
        session_id: str | None = None,
        custom_metadata: Mapping[str, object] | None = None,
    ) -> None:
        for ev in events:
            if not ev.content or not ev.content.parts:
                continue
            texts = [
                part.text.strip()
                for part in ev.content.parts
                if getattr(part, "text", None) and not getattr(part, "thought", False)
            ]
            combined = " ".join(t for t in texts if t).strip()
            if not combined:
                continue
            meta = dict(custom_metadata or {})
            meta["author"] = ev.author
            if session_id:
                meta["session_id"] = session_id
            self.remember(
                combined,
                category="session",
                app_name=app_name,
                user_id=user_id,
                source_run_id=session_id or "",
                metadata=meta,
                memory_id=f"ev_{ev.id}",
            )

    @override
    async def add_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        memories: Sequence[MemoryEntry],
        custom_metadata: Mapping[str, object] | None = None,
    ) -> None:
        for entry in memories:
            parts = entry.content.parts if entry.content and entry.content.parts else []
            text = " ".join(
                p.text.strip() for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False)
            ).strip()
            if not text:
                continue
            meta = dict(custom_metadata or {})
            if entry.custom_metadata:
                meta.update(entry.custom_metadata)
            if entry.author:
                meta["author"] = entry.author
            category = str(meta.get("category") or "experience")
            self.remember(
                text,
                category=category,
                app_name=app_name,
                user_id=user_id,
                metadata=meta,
                memory_id=entry.id or None,
            )

    @override
    async def delete_memory(
        self,
        *,
        app_name: str | None = None,
        user_id: str | None = None,
        memory_id: str | None = None,
    ) -> None:
        if not memory_id:
            return
        self.delete_memory_sync(memory_id, app_name=app_name, user_id=user_id)

    @override
    async def search_memory(
        self, *, app_name: str, user_id: str, query: str
    ) -> SearchMemoryResponse:
        matched = self.list_memories(
            app_name=app_name,
            user_id=user_id,
            query=query,
            limit=10,
        )
        entries: list[MemoryEntry] = []
        for item in matched:
            meta = dict(item.get("metadata") or {})
            meta.setdefault("category", item["category"])
            if item.get("source_run_id"):
                meta.setdefault("source_run_id", item["source_run_id"])
            author = str(meta.get("author") or "saber")
            entries.append(
                MemoryEntry(
                    id=item["id"],
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text=item["content"])],
                    ),
                    author=author,
                    timestamp=item["created_at"],
                    custom_metadata=meta,
                )
            )
        return SearchMemoryResponse(memories=entries)


class CoordinationRunStore(_SqliteBase):
    """Explicit state machine store for Saber coordination runs, daily token budget, and control flags."""

    def __init__(self, db_path: str | Path) -> None:
        super().__init__(db_path)

    def _create_tables(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saber_runs (
                id TEXT PRIMARY KEY,
                prompt TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'demo',
                status TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                ruling TEXT NOT NULL DEFAULT '',
                thread_id TEXT NOT NULL DEFAULT '',
                task_ids_json TEXT NOT NULL DEFAULT '[]',
                roundtable_id TEXT NOT NULL DEFAULT '',
                handoff_ids_json TEXT NOT NULL DEFAULT '[]',
                actions_json TEXT NOT NULL DEFAULT '[]',
                tokens_used INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        run_cols = {
            str(r[1]).lower()
            for r in conn.execute("PRAGMA table_info(saber_runs)").fetchall()
        }
        for col_name, col_ddl in (
            ("latency_ms", "INTEGER NOT NULL DEFAULT 0"),
            ("prompt_tokens", "INTEGER NOT NULL DEFAULT 0"),
            ("completion_tokens", "INTEGER NOT NULL DEFAULT 0"),
            ("usage_estimated", "INTEGER NOT NULL DEFAULT 1"),
            ("tool_trace_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("engine_mode", "TEXT NOT NULL DEFAULT ''"),
            ("llm_mode", "TEXT NOT NULL DEFAULT ''"),
            ("model_used", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col_name.lower() not in run_cols:
                conn.execute(f"ALTER TABLE saber_runs ADD COLUMN {col_name} {col_ddl}")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_saber_runs_created
            ON saber_runs(created_at DESC)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saber_budget_usage (
                day TEXT PRIMARY KEY,
                tokens_used INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saber_control_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        tokens_used = int(row["tokens_used"])
        prompt_tokens = int(row["prompt_tokens"]) if "prompt_tokens" in keys and row["prompt_tokens"] is not None else 0
        completion_tokens = int(row["completion_tokens"]) if "completion_tokens" in keys and row["completion_tokens"] is not None else 0
        usage_estimated = bool(int(row["usage_estimated"])) if "usage_estimated" in keys and row["usage_estimated"] is not None else True
        latency_ms = max(0, int(row["latency_ms"])) if "latency_ms" in keys and row["latency_ms"] is not None else 0
        tool_trace = list(_json_loads(row["tool_trace_json"], [])) if "tool_trace_json" in keys else []
        engine_mode = str(row["engine_mode"] or "") if "engine_mode" in keys else ""
        llm_mode = str(row["llm_mode"] or "") if "llm_mode" in keys else ""
        model_used = str(row["model_used"] or "") if "model_used" in keys else ""
        return {
            "id": row["id"],
            "prompt": row["prompt"],
            "scope": row["scope"],
            "status": row["status"],
            "summary": row["summary"],
            "ruling": row["ruling"],
            "thread_id": row["thread_id"],
            "task_ids": list(_json_loads(row["task_ids_json"], [])),
            "roundtable_id": row["roundtable_id"],
            "handoff_ids": list(_json_loads(row["handoff_ids_json"], [])),
            "actions": list(_json_loads(row["actions_json"], [])),
            "tool_trace": tool_trace,
            "latency_ms": latency_ms,
            "tokens_used": tokens_used,
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": tokens_used,
                "estimated": usage_estimated,
            },
            "engine_mode": engine_mode,
            "llm_mode": llm_mode,
            "model_used": model_used,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_run(
        self,
        prompt: str,
        *,
        scope: str = "demo",
        status: str = "active",
        run_id: str | None = None,
        engine_mode: str = "",
        llm_mode: str = "",
        model_used: str = "",
    ) -> dict[str, Any]:
        if status not in RUN_STATUSES:
            raise ValueError(f"Invalid coordination run status: {status!r}")
        rid = str(run_id).strip() if run_id else _new_id("run")
        now = _utc_now()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO saber_runs
                            (id, prompt, scope, status, summary, ruling, thread_id,
                             task_ids_json, roundtable_id, handoff_ids_json, actions_json,
                             tokens_used, latency_ms, prompt_tokens, completion_tokens,
                             usage_estimated, tool_trace_json, engine_mode, llm_mode, model_used,
                             created_at, updated_at)
                        VALUES (?, ?, ?, ?, '', '', '', '[]', '', '[]', '[]', 0, 0, 0, 0, 1, '[]', ?, ?, ?, ?, ?)
                        """,
                        (
                            rid,
                            str(prompt or "")[:4000],
                            str(scope or "demo"),
                            status,
                            str(engine_mode or "")[:64],
                            str(llm_mode or "")[:32],
                            str(model_used or "")[:128],
                            now,
                            now,
                        ),
                    )
                    row = conn.execute("SELECT * FROM saber_runs WHERE id=?", (rid,)).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_run(row)

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        summary: str | None = None,
        ruling: str | None = None,
        thread_id: str | None = None,
        task_ids: Sequence[str] | None = None,
        roundtable_id: str | None = None,
        handoff_ids: Sequence[str] | None = None,
        actions: Sequence[dict[str, Any]] | None = None,
        tokens_used: int | None = None,
        latency_ms: int | None = None,
        tool_trace: Sequence[dict[str, Any]] | None = None,
        usage: Mapping[str, Any] | None = None,
        engine_mode: str | None = None,
        llm_mode: str | None = None,
        model_used: str | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in RUN_STATUSES:
            raise ValueError(f"Invalid coordination run status: {status!r}")
        now = _utc_now()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute("SELECT * FROM saber_runs WHERE id=?", (run_id,)).fetchone()
                    if row is None:
                        conn.execute("ROLLBACK")
                        raise KeyError(f"Coordination run not found: {run_id}")
                    current = self._row_to_run(row)
                    new_status = status if status is not None else current["status"]
                    new_summary = summary if summary is not None else current["summary"]
                    new_ruling = ruling if ruling is not None else current["ruling"]
                    new_thread = thread_id if thread_id is not None else current["thread_id"]
                    new_tasks = list(task_ids) if task_ids is not None else current["task_ids"]
                    new_rt = roundtable_id if roundtable_id is not None else current["roundtable_id"]
                    new_handoffs = (
                        list(handoff_ids) if handoff_ids is not None else current["handoff_ids"]
                    )
                    new_actions = list(actions) if actions is not None else current["actions"]
                    new_trace = list(tool_trace) if tool_trace is not None else current["tool_trace"]
                    new_latency = max(0, int(latency_ms)) if latency_ms is not None else current["latency_ms"]
                    cur_usage = current["usage"]
                    new_prompt_tok = (
                        max(0, int(usage.get("prompt_tokens", cur_usage["prompt_tokens"])))
                        if usage is not None
                        else cur_usage["prompt_tokens"]
                    )
                    new_comp_tok = (
                        max(0, int(usage.get("completion_tokens", cur_usage["completion_tokens"])))
                        if usage is not None
                        else cur_usage["completion_tokens"]
                    )
                    new_est = (
                        bool(usage.get("estimated", cur_usage["estimated"]))
                        if usage is not None
                        else cur_usage["estimated"]
                    )
                    if tokens_used is not None:
                        new_tokens = max(0, int(tokens_used))
                    elif usage is not None and usage.get("total_tokens") is not None:
                        new_tokens = max(0, int(usage["total_tokens"]))
                    else:
                        new_tokens = current["tokens_used"]
                    new_engine = str(engine_mode) if engine_mode is not None else current["engine_mode"]
                    new_llm = str(llm_mode) if llm_mode is not None else current["llm_mode"]
                    new_model = str(model_used) if model_used is not None else current["model_used"]

                    conn.execute(
                        """
                        UPDATE saber_runs
                        SET status=?, summary=?, ruling=?, thread_id=?, task_ids_json=?,
                            roundtable_id=?, handoff_ids_json=?, actions_json=?,
                            tokens_used=?, latency_ms=?, prompt_tokens=?, completion_tokens=?,
                            usage_estimated=?, tool_trace_json=?, engine_mode=?, llm_mode=?,
                            model_used=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            new_status,
                            str(new_summary)[:4000],
                            str(new_ruling)[:4000],
                            str(new_thread),
                            _json_dumps(new_tasks),
                            str(new_rt),
                            _json_dumps(new_handoffs),
                            _json_dumps(new_actions),
                            new_tokens,
                            new_latency,
                            new_prompt_tok,
                            new_comp_tok,
                            1 if new_est else 0,
                            _json_dumps(new_trace),
                            new_engine[:64],
                            new_llm[:32],
                            new_model[:128],
                            now,
                            run_id,
                        ),
                    )
                    updated = conn.execute(
                        "SELECT * FROM saber_runs WHERE id=?", (run_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except KeyError:
                    raise
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert updated is not None
        return self._row_to_run(updated)

    def append_run_action(
        self,
        run_id: str,
        action: dict[str, Any],
        *,
        status: str | None = None,
        summary: str | None = None,
    ) -> dict[str, Any]:
        """Atomically append one action entry to a run inside a single SQLite write transaction."""
        if status is not None and status not in RUN_STATUSES:
            raise ValueError(f"Invalid coordination run status: {status!r}")
        now = _utc_now()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute("SELECT * FROM saber_runs WHERE id=?", (run_id,)).fetchone()
                    if row is None:
                        conn.execute("ROLLBACK")
                        raise KeyError(f"Coordination run not found: {run_id}")
                    current = self._row_to_run(row)
                    actions = [*current["actions"], dict(action)]
                    new_status = status if status is not None else current["status"]
                    new_summary = summary if summary is not None else current["summary"]
                    conn.execute(
                        """
                        UPDATE saber_runs
                        SET status=?, summary=?, actions_json=?, updated_at=?
                        WHERE id=?
                        """,
                        (new_status, str(new_summary)[:4000], _json_dumps(actions), now, run_id),
                    )
                    updated = conn.execute(
                        "SELECT * FROM saber_runs WHERE id=?", (run_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except KeyError:
                    raise
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        assert updated is not None
        return self._row_to_run(updated)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute("SELECT * FROM saber_runs WHERE id=?", (run_id,)).fetchone()
        return self._row_to_run(row) if row else None

    def list_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit or 20), 200))
        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT * FROM saber_runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        return [self._row_to_run(r) for r in rows]

    def find_runs_by_task(self, task_id: str) -> list[dict[str, Any]]:
        tid = str(task_id or "").strip()
        if not tid:
            return []
        matches = []
        for run in self.list_runs(limit=100):
            if tid in run["task_ids"]:
                matches.append(run)
        return matches

    def find_runs_by_roundtable(self, roundtable_id: str) -> list[dict[str, Any]]:
        rt = str(roundtable_id or "").strip()
        if not rt:
            return []
        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT * FROM saber_runs WHERE roundtable_id=? ORDER BY created_at DESC",
                    (rt,),
                ).fetchall()
        return [self._row_to_run(r) for r in rows]

    def count_runs(self) -> tuple[int, int]:
        with self._lock:
            with closing(self._connect()) as conn:
                total_row = conn.execute("SELECT COUNT(*) AS cnt FROM saber_runs").fetchone()
                placeholders = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
                active_row = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM saber_runs WHERE status IN ({placeholders})",
                    tuple(ACTIVE_RUN_STATUSES),
                ).fetchone()
        return (
            int(total_row["cnt"]) if total_row else 0,
            int(active_row["cnt"]) if active_row else 0,
        )

    def record_tokens(self, tokens: int, *, day: str | None = None) -> int:
        delta = max(0, int(tokens))
        day_key = day or _utc_day()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO saber_budget_usage(day, tokens_used) VALUES (?, ?)
                        ON CONFLICT(day) DO UPDATE SET tokens_used = saber_budget_usage.tokens_used + excluded.tokens_used
                        """,
                        (day_key, delta),
                    )
                    row = conn.execute(
                        "SELECT tokens_used FROM saber_budget_usage WHERE day=?",
                        (day_key,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        return int(row["tokens_used"]) if row else delta

    def tokens_used_today(self, *, day: str | None = None) -> int:
        day_key = day or _utc_day()
        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT tokens_used FROM saber_budget_usage WHERE day=?",
                    (day_key,),
                ).fetchone()
        return int(row["tokens_used"]) if row else 0

    def get_control_flags(self) -> dict[str, bool]:
        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT key, value FROM saber_control_state WHERE key IN ('paused', 'revoked')"
                ).fetchall()
        data = {r["key"]: r["value"] == "1" for r in rows}
        return {"paused": bool(data.get("paused", False)), "revoked": bool(data.get("revoked", False))}

    def set_control_flags(
        self, *, paused: bool | None = None, revoked: bool | None = None
    ) -> dict[str, bool]:
        now = _utc_now()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if paused is not None:
                        conn.execute(
                            """
                            INSERT INTO saber_control_state(key, value, updated_at) VALUES ('paused', ?, ?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                            """,
                            ("1" if paused else "0", now),
                        )
                    if revoked is not None:
                        conn.execute(
                            """
                            INSERT INTO saber_control_state(key, value, updated_at) VALUES ('revoked', ?, ?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                            """,
                            ("1" if revoked else "0", now),
                        )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        return self.get_control_flags()
