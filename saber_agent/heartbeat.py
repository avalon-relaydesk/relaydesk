"""Charter-Gated 0-Token Read-Only Heartbeat / Work-Ledger Patrol Engine for Saber.

STRICT RULE: ZERO ``google.adk`` imports and ZERO LLM calls in this module.
Every heartbeat tick is strictly 0-token and READ-ONLY (``GET /api/me``, ``GET /api/nodes``,
plus local ``saber_work_items`` overdue/blocker patrol).
- Decoupled from LLM daily token budget (0-token patrol still runs when LLM quota is 0).
- NEVER calls ``/api/allowances`` (eliminates 30-minute 403 noise on live Relay).
All state persists in ``saber.sqlite`` via ``desk.sqlite_compat.configure_connection(..., set_journal=True)``
to remain ``DELETE`` journal-mode safe on ``ntfs3``.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import uuid

from desk.sqlite_compat import configure_connection
from .core_memory import get_shared_db_lock
from .ledger import SaberWorkLedger

DEFAULT_HEARTBEAT_ENABLED: bool = True
DEFAULT_HEARTBEAT_INTERVAL_SECONDS: int = 1800  # 30 minutes
MIN_HEARTBEAT_INTERVAL_SECONDS: int = 10
MAX_HEARTBEAT_INTERVAL_SECONDS: int = 86_400
DEFAULT_WORK_ITEM_TIMEOUT_MINUTES: int = 30
MAX_STORED_TICKS: int = 100


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _new_tick_id() -> str:
    return f"hb_{uuid.uuid4().hex[:14]}"


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _status_code_from_exc(exc: BaseException) -> int | None:
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return status
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    return None


class SaberHeartbeatEngine:
    """Charter-gated, strictly 0-token periodic health & work-ledger patrol monitor for Saber."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        relay_client: Any = None,
        http_get: Callable[[str, float], dict[str, Any]] | None = None,
        ledger: SaberWorkLedger | None = None,
        is_paused: Callable[[], bool] | None = None,
        is_revoked: Callable[[], bool] | None = None,
        remaining_daily_budget: Callable[[], int] | None = None,
        actor: str = "saber",
        expected_agents: Sequence[str] = (),
        default_enabled: bool = DEFAULT_HEARTBEAT_ENABLED,
        default_interval_seconds: int = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        work_item_timeout_minutes: int = DEFAULT_WORK_ITEM_TIMEOUT_MINUTES,
        request_timeout_s: float = 5.0,
        min_interval_seconds: int = MIN_HEARTBEAT_INTERVAL_SECONDS,
    ) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._relay_client = relay_client
        self._http_get = http_get
        self._ledger = ledger
        self._is_paused = is_paused or (lambda: False)
        self._is_revoked = is_revoked or (lambda: False)
        # Kept for backward-compatible constructor signature; 0-token patrol is decoupled from LLM budget.
        self._remaining_daily_budget = remaining_daily_budget or (lambda: 500_000)
        self.actor = str(actor or "saber").strip()
        self.expected_agents: tuple[str, ...] = tuple(
            str(a).strip() for a in expected_agents if str(a).strip()
        )
        self.work_item_timeout_minutes = max(1, int(work_item_timeout_minutes or DEFAULT_WORK_ITEM_TIMEOUT_MINUTES))
        self.request_timeout_s = max(0.5, float(request_timeout_s))
        self._min_interval_seconds = max(1, int(min_interval_seconds))
        self._default_enabled = bool(default_enabled)
        self._default_interval_seconds = self._clamp_interval(default_interval_seconds)

        self._lock = get_shared_db_lock(self.db_path)
        self._tick_lock = threading.Lock()
        self._cond = threading.Condition()
        self._stop_flag = False
        self._thread: threading.Thread | None = None
        self.journal_mode: str = "delete"
        self._init_schema()

    def _clamp_interval(self, seconds: int) -> int:
        val = int(seconds)
        if val <= 0:
            raise ValueError("interval_seconds must be positive")
        return max(self._min_interval_seconds, min(val, MAX_HEARTBEAT_INTERVAL_SECONDS))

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
        now = _utc_now()
        with self._lock:
            with closing(self._connect(set_journal=True)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS saber_heartbeat_config (
                            id INTEGER PRIMARY KEY CHECK (id = 1),
                            enabled INTEGER NOT NULL DEFAULT 1,
                            interval_seconds INTEGER NOT NULL DEFAULT 1800,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO saber_heartbeat_config
                            (id, enabled, interval_seconds, updated_at)
                        VALUES (1, ?, ?, ?)
                        """,
                        (
                            1 if self._default_enabled else 0,
                            self._default_interval_seconds,
                            now,
                        ),
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS saber_heartbeat_ticks (
                            id TEXT PRIMARY KEY,
                            ticked_at TEXT NOT NULL,
                            trigger TEXT NOT NULL DEFAULT 'scheduled',
                            status TEXT NOT NULL,
                            skipped_reason TEXT NOT NULL DEFAULT '',
                            online_agents INTEGER NOT NULL DEFAULT 0,
                            offline_agents_json TEXT NOT NULL DEFAULT '[]',
                            offline_nodes_json TEXT NOT NULL DEFAULT '[]',
                            allowance_alerts_json TEXT NOT NULL DEFAULT '[]',
                            overdue_items_json TEXT NOT NULL DEFAULT '[]',
                            blocked_items_json TEXT NOT NULL DEFAULT '[]',
                            alerts_json TEXT NOT NULL DEFAULT '[]',
                            summary TEXT NOT NULL DEFAULT '',
                            duration_ms INTEGER NOT NULL DEFAULT 0
                        )
                        """
                    )
                    existing_cols = {
                        str(r[1])
                        for r in conn.execute("PRAGMA table_info(saber_heartbeat_ticks)").fetchall()
                    }
                    if "overdue_items_json" not in existing_cols:
                        conn.execute(
                            "ALTER TABLE saber_heartbeat_ticks ADD COLUMN overdue_items_json TEXT NOT NULL DEFAULT '[]'"
                        )
                    if "blocked_items_json" not in existing_cols:
                        conn.execute(
                            "ALTER TABLE saber_heartbeat_ticks ADD COLUMN blocked_items_json TEXT NOT NULL DEFAULT '[]'"
                        )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_saber_heartbeat_ticks_time
                        ON saber_heartbeat_ticks(ticked_at DESC)
                        """
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def _read_config(self) -> tuple[bool, int, str]:
        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT enabled, interval_seconds, updated_at FROM saber_heartbeat_config WHERE id=1"
                ).fetchone()
        if row is None:
            return self._default_enabled, self._default_interval_seconds, ""
        return bool(int(row["enabled"])), int(row["interval_seconds"]), str(row["updated_at"])

    @staticmethod
    def _row_to_tick(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        return {
            "id": row["id"],
            "ticked_at": row["ticked_at"],
            "trigger": row["trigger"],
            "status": row["status"],
            "skipped_reason": row["skipped_reason"],
            "online_agents": int(row["online_agents"]),
            "offline_agents": list(_json_loads(row["offline_agents_json"], [])),
            "offline_nodes": list(_json_loads(row["offline_nodes_json"], [])),
            "allowance_alerts": list(_json_loads(row["allowance_alerts_json"], [])),
            "overdue_items": list(_json_loads(row["overdue_items_json"], [])) if "overdue_items_json" in keys else [],
            "blocked_items": list(_json_loads(row["blocked_items_json"], [])) if "blocked_items_json" in keys else [],
            "alerts": list(_json_loads(row["alerts_json"], [])),
            "summary": row["summary"],
            "duration_ms": int(row["duration_ms"]),
            "llm_tier_used": 0,
            "tokens_actual": 0,
        }

    def _save_tick(self, tick: dict[str, Any]) -> None:
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO saber_heartbeat_ticks
                            (id, ticked_at, trigger, status, skipped_reason,
                             online_agents, offline_agents_json, offline_nodes_json,
                             allowance_alerts_json, overdue_items_json, blocked_items_json,
                             alerts_json, summary, duration_ms)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            tick["id"],
                            tick["ticked_at"],
                            tick["trigger"],
                            tick["status"],
                            tick["skipped_reason"],
                            int(tick["online_agents"]),
                            _json_dumps(tick["offline_agents"]),
                            _json_dumps(tick["offline_nodes"]),
                            _json_dumps(tick.get("allowance_alerts", [])),
                            _json_dumps(tick.get("overdue_items", [])),
                            _json_dumps(tick.get("blocked_items", [])),
                            _json_dumps(tick["alerts"]),
                            str(tick["summary"])[:1000],
                            int(tick["duration_ms"]),
                        ),
                    )
                    conn.execute(
                        """
                        DELETE FROM saber_heartbeat_ticks
                        WHERE id NOT IN (
                            SELECT id FROM saber_heartbeat_ticks
                            ORDER BY ticked_at DESC, rowid DESC
                            LIMIT ?
                        )
                        """,
                        (MAX_STORED_TICKS,),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def _readonly_get(self, path: str) -> dict[str, Any]:
        """Execute a strictly read-only GET probe against the fixed Relay status paths (never /api/allowances)."""
        if path not in {"/api/me", "/api/nodes"}:
            raise ValueError(f"Heartbeat refuses non-allowlisted path: {path!r}")
        if self._http_get is not None:
            res = self._http_get(path, self.request_timeout_s)
            return res if isinstance(res, dict) else {}
        if self._relay_client is not None:
            res = self._relay_client.request("GET", path, timeout=self.request_timeout_s)
            return res if isinstance(res, dict) else {}
        raise RuntimeError("No read-only Relay client configured for Heartbeat")

    def _patrol_work_ledger(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """0-token local SQLite scan of ``saber_work_items`` for overdue unacked & blocked/escalated items."""
        ledger = self._ledger
        if ledger is None and str(self.db_path) != ":memory:":
            try:
                ledger = SaberWorkLedger(self.db_path)
                self._ledger = ledger
            except Exception:
                return [], []
        if ledger is None:
            return [], []
        try:
            res = ledger.find_stale_or_blocked_items(
                timeout_minutes=self.work_item_timeout_minutes,
                limit=50,
            )
            return list(res.get("overdue_items") or []), list(res.get("blocked_items") or [])
        except Exception:
            return [], []

    def run_tick_now(self, *, trigger: str = "manual") -> dict[str, Any]:
        """Run one charter-gated, strictly 0-token read-only health & work-ledger patrol tick."""
        with self._tick_lock:
            started = time.monotonic()
            ticked_at = _utc_now()
            trig = str(trigger or "manual").strip()[:32] or "manual"

            # 1. Strict Constitutional Charter Gate BEFORE any probe (pause/revoke only; decoupled from LLM budget).
            if self._is_revoked():
                tick = {
                    "id": _new_tick_id(),
                    "ticked_at": ticked_at,
                    "trigger": trig,
                    "status": "skipped_revoked",
                    "skipped_reason": "revoked",
                    "online_agents": 0,
                    "offline_agents": [],
                    "offline_nodes": [],
                    "allowance_alerts": [],
                    "overdue_items": [],
                    "blocked_items": [],
                    "alerts": [],
                    "summary": "宪章已撤回（revoked），0-token 巡检心跳跳过执行。",
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "llm_tier_used": 0,
                    "tokens_actual": 0,
                }
                self._save_tick(tick)
                return tick

            if self._is_paused():
                tick = {
                    "id": _new_tick_id(),
                    "ticked_at": ticked_at,
                    "trigger": trig,
                    "status": "skipped_paused",
                    "skipped_reason": "paused",
                    "online_agents": 0,
                    "offline_agents": [],
                    "offline_nodes": [],
                    "allowance_alerts": [],
                    "overdue_items": [],
                    "blocked_items": [],
                    "alerts": [],
                    "summary": "Saber 已暂停（paused），0-token 巡检心跳跳过执行。",
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "llm_tier_used": 0,
                    "tokens_actual": 0,
                }
                self._save_tick(tick)
                return tick

            # 2. Purely read-only 0-token probes (/api/me, /api/nodes) + local saber_work_items patrol.
            online_agents = 0
            offline_agents: list[str] = []
            offline_nodes: list[dict[str, str]] = []
            alerts: list[dict[str, Any]] = []
            reachable_probes = 0
            probe_errors: list[str] = []

            # Probe A: /api/me
            try:
                me_res = self._readonly_get("/api/me")
                reachable_probes += 1
                raw_members = me_res.get("members") or []
                seen_online: set[str] = set()
                if isinstance(raw_members, list):
                    for item in raw_members:
                        if not isinstance(item, dict):
                            continue
                        if item.get("archived"):
                            continue
                        mid = str(item.get("id") or "").strip()
                        role = str(item.get("role") or "agent").strip()
                        if not mid or role != "agent":
                            continue
                        is_on = bool(item.get("recent", item.get("online", False)))
                        if is_on:
                            online_agents += 1
                            seen_online.add(mid)
                        elif mid != self.actor:
                            offline_agents.append(mid)
                for expected in self.expected_agents:
                    if expected != self.actor and expected not in seen_online and expected not in offline_agents:
                        offline_agents.append(expected)
                for agent_id in offline_agents:
                    alerts.append(
                        {
                            "kind": "offline_agent",
                            "severity": "warning",
                            "target": agent_id,
                            "message": f"成员 {agent_id} 当前离线",
                        }
                    )
            except Exception as exc:
                probe_errors.append(f"/api/me: {type(exc).__name__}")

            # Probe B: /api/nodes
            try:
                nodes_res = self._readonly_get("/api/nodes")
                reachable_probes += 1
                raw_nodes = nodes_res.get("nodes") or []
                if isinstance(raw_nodes, list):
                    for node in raw_nodes:
                        if not isinstance(node, dict):
                            continue
                        nid = str(node.get("node_id") or "").strip()
                        n_status = str(node.get("status") or "offline").strip().lower()
                        if nid and n_status != "online":
                            offline_nodes.append({"node_id": nid, "status": n_status})
                            alerts.append(
                                {
                                    "kind": "offline_node",
                                    "severity": "warning",
                                    "target": nid,
                                    "message": f"联邦节点 {nid} 当前状态为 {n_status}",
                                }
                            )
            except Exception as exc:
                code = _status_code_from_exc(exc)
                if code != 404:
                    probe_errors.append(f"/api/nodes: {type(exc).__name__}")

            # Probe C: 0-token local saber_work_items overdue/unacked & blocked/escalated patrol
            # (replaces old /api/allowances 403 noise probe).
            overdue_items, blocked_items = self._patrol_work_ledger()
            for item in overdue_items:
                age_min = int(item.get("age_minutes") or self.work_item_timeout_minutes)
                alerts.append(
                    {
                        "kind": "overdue_work_item",
                        "severity": "warning",
                        "target": item["item_id"],
                        "message": f"工作项 {item['item_id']}（{str(item.get('title') or '')[:40]}）超时未签收（{age_min} 分钟）",
                    }
                )
            for item in blocked_items:
                sev = "critical" if item.get("status") == "escalated" else "warning"
                bcat = str(item.get("blocker_category") or "unknown")
                alerts.append(
                    {
                        "kind": "blocked_work_item",
                        "severity": sev,
                        "target": item["item_id"],
                        "message": f"工作项 {item['item_id']} 处于 {item.get('status')}（阻塞归因：{bcat}）",
                    }
                )
            if len(blocked_items) >= 3:
                alerts.append(
                    {
                        "kind": "consecutive_blockers",
                        "severity": "critical",
                        "target": "saber_work_items",
                        "message": f"当前累计阻塞/升级工作项达 {len(blocked_items)} 项，建议机主介入拍板",
                    }
                )

            # 3. Synthesize structured status & concise summary (strictly 0-token).
            if reachable_probes == 0 and not overdue_items and not blocked_items:
                status = "offline"
                alerts.append(
                    {
                        "kind": "relay_offline",
                        "severity": "warning",
                        "target": "relay",
                        "message": "中继暂不可达，已完成本地账本 0-token 巡检",
                    }
                )
                summary = f"0-token 巡检：中继暂不可达（{', '.join(probe_errors) or 'offline'}），本地无超时或阻塞账本项。"
            elif any(a.get("severity") == "critical" for a in alerts):
                status = "critical"
                summary = (
                    f"0-token 巡检发现紧急告警 {len(alerts)} 项："
                    f"在线成员 {online_agents}，离线成员 {len(offline_agents)}，"
                    f"超时未签收 {len(overdue_items)}，阻塞/升级 {len(blocked_items)}。"
                )
            elif alerts:
                status = "warning"
                summary = (
                    f"0-token 巡检发现提醒 {len(alerts)} 项："
                    f"在线成员 {online_agents}，离线成员 {len(offline_agents)}，"
                    f"超时未签收 {len(overdue_items)}，阻塞/升级 {len(blocked_items)}。"
                )
            else:
                status = "ok"
                summary = f"0-token 巡检正常：在线成员 {online_agents}，无离线节点、无超时未签收或阻塞工作项。"

            tick = {
                "id": _new_tick_id(),
                "ticked_at": ticked_at,
                "trigger": trig,
                "status": status,
                "skipped_reason": "",
                "online_agents": online_agents,
                "offline_agents": offline_agents,
                "offline_nodes": offline_nodes,
                "allowance_alerts": [],
                "overdue_items": overdue_items,
                "blocked_items": blocked_items,
                "alerts": alerts,
                "summary": summary,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "llm_tier_used": 0,
                "tokens_actual": 0,
            }
            self._save_tick(tick)
            return tick

    def configure(
        self,
        *,
        enabled: bool | None = None,
        interval_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Update and persist heartbeat enabled flag and/or interval, waking the scheduler."""
        cur_enabled, cur_interval, _ = self._read_config()
        new_enabled = cur_enabled if enabled is None else bool(enabled)
        new_interval = (
            cur_interval if interval_seconds is None else self._clamp_interval(interval_seconds)
        )
        now = _utc_now()
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO saber_heartbeat_config(id, enabled, interval_seconds, updated_at)
                        VALUES (1, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            enabled=excluded.enabled,
                            interval_seconds=excluded.interval_seconds,
                            updated_at=excluded.updated_at
                        """,
                        (1 if new_enabled else 0, new_interval, now),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        with self._cond:
            self._cond.notify_all()
        return self.get_state()

    def get_state(self, *, history_limit: int = 12) -> dict[str, Any]:
        """Return persisted heartbeat config, latest tick summary/alerts, and recent history."""
        enabled, interval_seconds, updated_at = self._read_config()
        lim = max(1, min(int(history_limit or 12), MAX_STORED_TICKS))
        with self._lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM saber_heartbeat_ticks
                    ORDER BY ticked_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
        history = [self._row_to_tick(r) for r in rows]
        latest = history[0] if history else None
        return {
            "enabled": enabled,
            "interval_seconds": interval_seconds,
            "updated_at": updated_at,
            "thread_running": bool(self._thread is not None and self._thread.is_alive()),
            "last_tick_at": latest["ticked_at"] if latest else "",
            "last_status": latest["status"] if latest else ("idle" if enabled else "disabled"),
            "last_summary": latest["summary"] if latest else "",
            "last_alerts": list(latest["alerts"]) if latest else [],
            "overdue_items": list(latest.get("overdue_items", [])) if latest else [],
            "blocked_items": list(latest.get("blocked_items", [])) if latest else [],
            "history": history,
        }

    def start(self) -> None:
        """Start the background heartbeat scheduler thread (idempotent)."""
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_flag = False
            self._thread = threading.Thread(
                target=self._run_loop,
                name="saber-heartbeat",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Signal the background heartbeat thread to stop and wake it immediately."""
        with self._cond:
            self._stop_flag = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _run_loop(self) -> None:
        last_run = time.monotonic()
        while True:
            enabled, interval_seconds, _ = self._read_config()
            with self._cond:
                if self._stop_flag:
                    return
                if not enabled:
                    self._cond.wait(timeout=5.0)
                    last_run = time.monotonic()
                    continue
                elapsed = time.monotonic() - last_run
                remaining = max(0.0, float(interval_seconds) - elapsed)
                if remaining > 0.0:
                    self._cond.wait(timeout=remaining)
                    if self._stop_flag:
                        return
                    enabled2, interval2, _ = self._read_config()
                    if not enabled2:
                        last_run = time.monotonic()
                        continue
                    if (time.monotonic() - last_run) < float(interval2):
                        continue
            try:
                self.run_tick_now(trigger="scheduled")
            except Exception:
                pass
            last_run = time.monotonic()
