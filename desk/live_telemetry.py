"""Real-time Multi-Agent Token Throughput (tok/s) & Quota Ring Telemetry Collector.

Strictly read-only local log observer + Avalon Model Gateway usage ledger reader:
- NEVER reads or exposes credentials, cookies, prompts, or conversation text.
- Computes authentic step-level generation throughput (`output_tokens / delta_t`) for:
  1. Antigravity (`~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl`
     + `conversation_summaries.db` RUNNING indicator)
  2. Claude Code (`~/.claude/projects/**/*.jsonl`)
  3. Codex (`~/.codex/sessions/**/*.jsonl`)
  4. Avalon Model Gateway (`<state>/model-usage.sqlite` real `tps` per agent, e.g. saber / custom)
- Merges safe numeric quota metrics from `desk.allowances` plus optional user-defined
  5h token budgets stored in `<state>/telemetry-budgets.json` (0600 private permissions)
  so tools without official quota headers (like Antigravity) can still render an honest,
  user-calibrated quota ring.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from .fs_compat import atomic_write_text, ensure_private_dir
from .store import Fault


BUDGETS_FILENAME = "telemetry-budgets.json"
ACTIVE_WINDOW_SECONDS = 30.0
RECENT_SCAN_WINDOW_SECONDS = 25 * 60.0
MAX_TAIL_BYTES = 128 * 1024
MAX_RECENT_FILES = 8
MIN_STEP_DELTA_SECONDS = 0.4
MAX_STEP_DELTA_SECONDS = 180.0
MAX_PLAUSIBLE_TPS = 1500.0
MIN_BUDGET_TOKENS = 10_000
MAX_BUDGET_TOKENS = 10_000_000_000

AGENT_DISPLAY_CATALOG: tuple[dict[str, str], ...] = (
    {"id": "antigravity", "short": "A", "name": "Antigravity"},
    {"id": "claude", "short": "C", "name": "Claude Code"},
    {"id": "codex", "short": "X", "name": "Codex"},
    {"id": "saber", "short": "S", "name": "Saber"},
    {"id": "hermes", "short": "H", "name": "Hermes"},
    {"id": "gemini_cli", "short": "G", "name": "Gemini CLI"},
    {"id": "opencode", "short": "O", "name": "OpenCode"},
)
AGENT_META_BY_ID: dict[str, dict[str, str]] = {item["id"]: item for item in AGENT_DISPLAY_CATALOG}


def _safe_int(val: Any) -> int:
    try:
        if isinstance(val, bool) or val is None:
            return 0
        return max(0, int(float(val)))
    except (TypeError, ValueError):
        return 0


def _safe_float(val: Any) -> float:
    try:
        if isinstance(val, bool) or val is None:
            return 0.0
        num = float(val)
        if num != num or num in (float("inf"), float("-inf")):
            return 0.0
        return max(0.0, num)
    except (TypeError, ValueError):
        return 0.0


def _parse_iso_epoch(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        num = float(raw)
        if num <= 0:
            return None
        if num > 1e14:
            return num / 1e9
        if num > 1e11:
            return num / 1e3
        return num
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_iso_epoch(int(text))
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _tail_lines(path: Path, max_bytes: int = MAX_TAIL_BYTES) -> list[str]:
    try:
        size = path.stat().st_size
        if size <= 0:
            return []
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read()
                nl = raw.find(b"\n")
                if nl >= 0:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
        return raw.decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []


def _sqlite_ro_connect(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file() or db_path.is_symlink():
        return None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=0.4)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        try:
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=0.4)
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            return None


def _appdata_dirs(home: Path, env: dict[str, str]) -> list[Path]:
    dirs: list[Path] = []
    for key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        val = (env.get(key) or "").strip()
        if val:
            p = Path(val)
            if p.is_dir() and p not in dirs:
                dirs.append(p)
    for fallback in (
        home / "AppData" / "Roaming",
        home / "AppData" / "Local",
        home / ".config",
        home / "Library" / "Application Support",
    ):
        if fallback.is_dir() and fallback not in dirs:
            dirs.append(fallback)
    return dirs


def _normalize_agent_id(raw: str) -> str:
    clean = str(raw or "").strip().lower().replace("-", "_")
    if clean in {"agy", "gemini", "google", "antigravity"}:
        return "antigravity"
    if clean in {"claude_code", "anthropic", "claude"}:
        return "claude"
    if clean in {"openai", "codex_cli", "codex"}:
        return "codex"
    if clean in {"saber_agent", "saber"}:
        return "saber"
    if clean in {"hermes_agent", "expert", "hermes"}:
        return "hermes"
    if clean in {"gemini_cli"}:
        return "gemini_cli"
    if clean in {"opencode"}:
        return "opencode"
    return clean


def _tone_for_remaining(remaining_pct: float | None) -> str:
    if remaining_pct is None:
        return "neutral"
    if remaining_pct <= 10.0:
        return "danger"
    if remaining_pct <= 25.0:
        return "warn"
    return "ok"


def read_user_budgets(state_dir: Path | None) -> dict[str, int]:
    if state_dir is None:
        return {}
    path = Path(state_dir) / BUDGETS_FILENAME
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        aid = _normalize_agent_id(k)
        tok = _safe_int(v)
        if aid and MIN_BUDGET_TOKENS <= tok <= MAX_BUDGET_TOKENS:
            out[aid] = tok
    return out


def write_user_budget(state_dir: Path, agent_id: str, budget_5h_tokens: int | None) -> dict[str, int]:
    aid = _normalize_agent_id(agent_id)
    if not aid or len(aid) > 48:
        raise Fault(400, "无效的 agent_id")
    budgets = read_user_budgets(state_dir)
    if budget_5h_tokens is None or budget_5h_tokens == 0:
        budgets.pop(aid, None)
    else:
        val = _safe_int(budget_5h_tokens)
        if val < MIN_BUDGET_TOKENS or val > MAX_BUDGET_TOKENS:
            raise Fault(400, f"5h 预算上限须在 {MIN_BUDGET_TOKENS} 到 {MAX_BUDGET_TOKENS} tokens 之间")
        budgets[aid] = val
    ensure_private_dir(state_dir, parents=True, exist_ok=True)
    atomic_write_text(
        Path(state_dir) / BUDGETS_FILENAME,
        json.dumps(budgets, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        mode=0o600,
    )
    return budgets


class LiveTelemetryCollector:
    """Fast incremental collector for real multi-agent token/s throughput and quota rings."""

    def __init__(
        self,
        state_dir: Path | None = None,
        *,
        home_dir: Path | None = None,
        env: dict[str, str] | None = None,
        allowances_engine: Any = None,
    ) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self._home_override = Path(home_dir) if home_dir is not None else None
        self._env_override = dict(env) if env is not None else None
        self._allowances_engine = allowances_engine
        self._lock = threading.Lock()
        self._file_cache: dict[tuple[str, str], tuple[int, int, dict[str, Any]]] = {}
        self._history: dict[str, list[tuple[float, float]]] = {}
        self._allowances_cache: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})
        self._allowances_generation = 0

    def _home(self) -> Path:
        return self._home_override if self._home_override is not None else Path.home()

    def _env(self) -> dict[str, str]:
        return self._env_override if self._env_override is not None else dict(os.environ)

    def _parse_antigravity_file(self, path: Path, mtime_ns: int, size: int) -> dict[str, Any]:
        key = ("antigravity", str(path))
        with self._lock:
            cached = self._file_cache.get(key)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                return dict(cached[2])

        lines = _tail_lines(path, MAX_TAIL_BYTES)
        last_earlier_ts: float | None = None
        last_seen_ts: float | None = None
        latest_step: dict[str, Any] = {}
        running_detected = False

        for line in lines:
            if not line or line[0] != "{":
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            ts = _parse_iso_epoch(obj.get("created_at") or obj.get("timestamp"))
            if ts is not None and last_seen_ts is not None and ts > last_seen_ts:
                last_earlier_ts = last_seen_ts
            status = str(obj.get("status") or "").upper()
            step_type = str(obj.get("type") or "").upper()
            out_tok = _safe_int(obj.get("output_tokens"))
            in_tok = _safe_int(obj.get("input_tokens"))
            cache_tok = _safe_int(obj.get("cache_read_tokens"))

            if status == "RUNNING":
                running_detected = True
            elif status == "DONE":
                running_detected = False

            if step_type == "PLANNER_RESPONSE" and out_tok > 0 and ts is not None:
                dt: float | None = None
                if last_earlier_ts is not None and ts > last_earlier_ts:
                    dt = ts - last_earlier_ts
                if dt is None or dt < MIN_STEP_DELTA_SECONDS:
                    dt = max(1.0, min(4.0, out_tok / 80.0))
                elif dt > MAX_STEP_DELTA_SECONDS:
                    dt = MAX_STEP_DELTA_SECONDS
                tps = min(MAX_PLAUSIBLE_TPS, round(out_tok / dt, 1))
                latest_step = {
                    "ts": ts,
                    "tps": tps,
                    "output_tokens": out_tok,
                    "input_tokens": in_tok,
                    "cache_read_tokens": cache_tok,
                    "delta_s": round(dt, 2),
                    "model": str(obj.get("model") or "").strip(),
                    "source": "antigravity_transcript",
                }
            if ts is not None:
                last_seen_ts = ts

        if latest_step:
            latest_step["running_step"] = running_detected
        elif running_detected:
            latest_step = {"running_step": True, "ts": mtime_ns / 1e9, "tps": 0.0, "source": "antigravity_transcript"}

        with self._lock:
            if len(self._file_cache) > 128:
                self._file_cache.clear()
            self._file_cache[key] = (mtime_ns, size, dict(latest_step))
        return latest_step

    def _collect_antigravity_live(self, home: Path, env: dict[str, str], now_epoch: float) -> dict[str, Any]:
        roots: list[Path] = []
        for cand in (
            home / ".gemini" / "antigravity",
            *[base / "Antigravity" for base in _appdata_dirs(home, env)],
        ):
            if cand.is_dir():
                r = cand.resolve()
                if r not in roots:
                    roots.append(r)

        if not roots:
            return {}

        best: dict[str, Any] = {"installed": True}
        running_convs = 0
        recent_cut = now_epoch - RECENT_SCAN_WINDOW_SECONDS

        for agy_root in roots:
            brain = agy_root / "brain"
            if brain.is_dir():
                cands: list[tuple[int, int, Path]] = []
                try:
                    with os.scandir(brain) as it:
                        for entry in it:
                            try:
                                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                                    continue
                                tf = Path(entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
                                if tf.is_file() and not tf.is_symlink():
                                    st = tf.stat()
                                    if st.st_mtime >= recent_cut:
                                        cands.append((st.st_mtime_ns, st.st_size, tf))
                            except OSError:
                                continue
                except OSError:
                    pass
                cands.sort(key=lambda item: item[0], reverse=True)
                for mtime_ns, size, tf in cands[:MAX_RECENT_FILES]:
                    parsed = self._parse_antigravity_file(tf, mtime_ns, size)
                    if not parsed:
                        continue
                    cur_ts = float(parsed.get("ts") or 0.0)
                    if cur_ts > float(best.get("ts") or 0.0):
                        best = {"installed": True, **parsed}

            cdb = agy_root / "conversation_summaries.db"
            conn = _sqlite_ro_connect(cdb)
            if conn is not None:
                try:
                    with closing(conn):
                        cols = {r[1] for r in conn.execute("PRAGMA table_info(conversation_summaries)")}
                        if "status" in cols:
                            for row in conn.execute("SELECT status FROM conversation_summaries"):
                                if "RUNNING" in str(row[0] or "").upper():
                                    running_convs += 1
                except sqlite3.Error:
                    pass

        if running_convs > 0 or best.get("running_step"):
            best["streaming"] = True
            best["running_conversations"] = running_convs
        return best

    def _parse_claude_file(self, path: Path, mtime_ns: int, size: int) -> dict[str, Any]:
        key = ("claude", str(path))
        with self._lock:
            cached = self._file_cache.get(key)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                return dict(cached[2])

        lines = _tail_lines(path, MAX_TAIL_BYTES)
        prev_ts: float | None = None
        latest: dict[str, Any] = {}
        for line in lines:
            if not line or line[0] != "{":
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            ts = _parse_iso_epoch(obj.get("timestamp") or obj.get("created_at"))
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else obj.get("usage")
            if isinstance(usage, dict) and ts is not None:
                out_tok = _safe_int(usage.get("output_tokens") or usage.get("completion_tokens"))
                if out_tok > 0:
                    dt = (ts - prev_ts) if (prev_ts is not None and ts >= prev_ts) else None
                    if dt is None or dt < MIN_STEP_DELTA_SECONDS:
                        dt = max(MIN_STEP_DELTA_SECONDS, min(3.0, out_tok / 90.0))
                    elif dt > MAX_STEP_DELTA_SECONDS:
                        dt = MAX_STEP_DELTA_SECONDS
                    latest = {
                        "ts": ts,
                        "tps": min(MAX_PLAUSIBLE_TPS, round(out_tok / dt, 1)),
                        "output_tokens": out_tok,
                        "input_tokens": _safe_int(usage.get("input_tokens") or usage.get("prompt_tokens")),
                        "delta_s": round(dt, 2),
                        "model": str(msg.get("model") or obj.get("model") or "").strip(),
                        "source": "claude_jsonl",
                    }
            if ts is not None:
                prev_ts = ts

        with self._lock:
            self._file_cache[key] = (mtime_ns, size, dict(latest))
        return latest

    def _collect_claude_live(self, home: Path, now_epoch: float) -> dict[str, Any]:
        claude_root = home / ".claude"
        if not claude_root.is_dir():
            return {}
        projects = claude_root / "projects"
        best: dict[str, Any] = {"installed": True}
        if not projects.is_dir():
            return best
        recent_cut = now_epoch - RECENT_SCAN_WINDOW_SECONDS
        cands: list[tuple[int, int, Path]] = []
        try:
            for dirpath, _dirnames, filenames in os.walk(projects):
                for fn in filenames:
                    if not fn.endswith(".jsonl"):
                        continue
                    fp = Path(dirpath) / fn
                    try:
                        if fp.is_symlink():
                            continue
                        st = fp.stat()
                        if st.st_mtime >= recent_cut:
                            cands.append((st.st_mtime_ns, st.st_size, fp))
                    except OSError:
                        continue
        except OSError:
            pass
        cands.sort(key=lambda item: item[0], reverse=True)
        for mtime_ns, size, fp in cands[:MAX_RECENT_FILES]:
            parsed = self._parse_claude_file(fp, mtime_ns, size)
            if parsed and float(parsed.get("ts") or 0.0) > float(best.get("ts") or 0.0):
                best = {"installed": True, **parsed}
        return best

    def _parse_codex_file(self, path: Path, mtime_ns: int, size: int) -> dict[str, Any]:
        key = ("codex", str(path))
        with self._lock:
            cached = self._file_cache.get(key)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                return dict(cached[2])

        lines = _tail_lines(path, MAX_TAIL_BYTES)
        prev_ts: float | None = None
        prev_total_out: int | None = None
        latest: dict[str, Any] = {}
        model_hint = ""
        for line in lines:
            if not line or line[0] != "{":
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            ts = _parse_iso_epoch(obj.get("timestamp") or obj.get("created_at"))
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if payload.get("model"):
                model_hint = str(payload.get("model") or "").strip()
            info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
            last_usage = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
            total_usage = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else None

            out_tok = 0
            in_tok = 0
            if last_usage:
                out_tok = _safe_int(last_usage.get("output_tokens") or last_usage.get("completion_tokens"))
                in_tok = _safe_int(last_usage.get("input_tokens") or last_usage.get("prompt_tokens"))
            elif total_usage:
                tot_out = _safe_int(total_usage.get("output_tokens"))
                if prev_total_out is not None and tot_out > prev_total_out:
                    out_tok = tot_out - prev_total_out
                prev_total_out = tot_out

            if out_tok > 0 and ts is not None:
                dt = (ts - prev_ts) if (prev_ts is not None and ts >= prev_ts) else None
                if dt is None or dt < MIN_STEP_DELTA_SECONDS:
                    dt = max(MIN_STEP_DELTA_SECONDS, min(3.0, out_tok / 100.0))
                elif dt > MAX_STEP_DELTA_SECONDS:
                    dt = MAX_STEP_DELTA_SECONDS
                latest = {
                    "ts": ts,
                    "tps": min(MAX_PLAUSIBLE_TPS, round(out_tok / dt, 1)),
                    "output_tokens": out_tok,
                    "input_tokens": in_tok,
                    "delta_s": round(dt, 2),
                    "model": model_hint,
                    "source": "codex_jsonl",
                }
            if ts is not None:
                prev_ts = ts

        with self._lock:
            self._file_cache[key] = (mtime_ns, size, dict(latest))
        return latest

    def _collect_codex_live(self, home: Path, env: dict[str, str], now_epoch: float) -> dict[str, Any]:
        codex_home = Path((env.get("CODEX_HOME") or "").strip()) if env.get("CODEX_HOME") else (home / ".codex")
        if not codex_home.is_dir():
            return {}
        sessions = codex_home / "sessions"
        best: dict[str, Any] = {"installed": True}
        if not sessions.is_dir():
            return best
        recent_cut = now_epoch - RECENT_SCAN_WINDOW_SECONDS
        cands: list[tuple[int, int, Path]] = []
        try:
            for dirpath, _dirnames, filenames in os.walk(sessions):
                for fn in filenames:
                    if not fn.endswith(".jsonl"):
                        continue
                    fp = Path(dirpath) / fn
                    try:
                        if fp.is_symlink():
                            continue
                        st = fp.stat()
                        if st.st_mtime >= recent_cut:
                            cands.append((st.st_mtime_ns, st.st_size, fp))
                    except OSError:
                        continue
        except OSError:
            pass
        cands.sort(key=lambda item: item[0], reverse=True)
        for mtime_ns, size, fp in cands[:MAX_RECENT_FILES]:
            parsed = self._parse_codex_file(fp, mtime_ns, size)
            if parsed and float(parsed.get("ts") or 0.0) > float(best.get("ts") or 0.0):
                best = {"installed": True, **parsed}
        return best

    def _collect_gateway_usage_live(self, now_epoch: float) -> dict[str, dict[str, Any]]:
        if self.state_dir is None:
            return {}
        db_candidates = (
            self.state_dir / "model-usage.sqlite",
            self.state_dir / "gateway-usage.sqlite",
        )
        results: dict[str, dict[str, Any]] = {}
        for db in db_candidates:
            conn = _sqlite_ro_connect(db)
            if conn is None:
                continue
            try:
                with closing(conn):
                    rows = conn.execute(
                        "SELECT timestamp, agent, model, completion_tokens, prompt_tokens, tps, latency_ms "
                        "FROM requests ORDER BY id DESC LIMIT 40"
                    ).fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                aid = _normalize_agent_id(row["agent"] or "saber")
                if not aid or aid == "unknown":
                    aid = "saber"
                ts = _parse_iso_epoch(row["timestamp"])
                if ts is None or now_epoch - ts > RECENT_SCAN_WINDOW_SECONDS:
                    continue
                tps = _safe_float(row["tps"])
                out_tok = _safe_int(row["completion_tokens"])
                lat_ms = _safe_float(row["latency_ms"])
                if tps <= 0.0 and out_tok > 0 and lat_ms > 50.0:
                    tps = min(MAX_PLAUSIBLE_TPS, round(out_tok / (lat_ms / 1000.0), 1))
                cur = results.get(aid)
                if cur is None or ts > float(cur.get("ts") or 0.0):
                    results[aid] = {
                        "installed": True,
                        "ts": ts,
                        "tps": round(tps, 1),
                        "output_tokens": out_tok,
                        "input_tokens": _safe_int(row["prompt_tokens"]),
                        "delta_s": round(lat_ms / 1000.0, 2) if lat_ms > 0 else 0.0,
                        "model": str(row["model"] or "").strip(),
                        "source": "model_gateway",
                    }
        return results

    def invalidate_allowances(self) -> None:
        """Drop the floating panel cache, even if a previous read is in flight."""
        with self._lock:
            self._allowances_cache = (0.0, {})
            self._allowances_generation += 1

    def _read_allowances_map(self, now_epoch: float) -> dict[str, dict[str, Any]]:
        with self._lock:
            generation = self._allowances_generation
            cached_ts, cached_map = self._allowances_cache
            if cached_map and (now_epoch - cached_ts) < 12.0:
                return dict(cached_map)

        out: dict[str, dict[str, Any]] = {}
        engine = self._allowances_engine
        if engine is None and self.state_dir is not None:
            try:
                from . import allowances as allowances_mod

                engine = allowances_mod.AllowancesEngine(self.state_dir)
                self._allowances_engine = engine
            except Exception:
                engine = None
        if engine is not None:
            try:
                snap = engine.snapshot()
                subs = snap.get("subscriptions") if isinstance(snap, dict) else []
                for sub in subs or ():
                    if not isinstance(sub, dict):
                        continue
                    aid = _normalize_agent_id(sub.get("id") or "")
                    if aid:
                        out[aid] = sub
            except Exception:
                out = {}

        with self._lock:
            if generation == self._allowances_generation:
                self._allowances_cache = (now_epoch, dict(out))
        return out

    def _record_sparkline(self, aid: str, now_epoch: float, tps: float) -> list[float]:
        with self._lock:
            buf = self._history.setdefault(aid, [])
            if not buf or (now_epoch - buf[-1][0]) >= 1.2:
                buf.append((now_epoch, round(tps, 1)))
            else:
                buf[-1] = (now_epoch, round(tps, 1))
            cutoff = now_epoch - 60.0
            buf[:] = [(t, v) for t, v in buf if t >= cutoff][-24:]
            return [v for _, v in buf]

    def snapshot(self, *, now_epoch: float | None = None, include_idle: bool = True) -> dict[str, Any]:
        now = time.time() if now_epoch is None else float(now_epoch)
        home = self._home()
        env = self._env()

        live_map: dict[str, dict[str, Any]] = {}
        ag = self._collect_antigravity_live(home, env, now)
        if ag:
            live_map["antigravity"] = ag
        cl = self._collect_claude_live(home, now)
        if cl:
            live_map["claude"] = cl
        cx = self._collect_codex_live(home, env, now)
        if cx:
            live_map["codex"] = cx

        gw_map = self._collect_gateway_usage_live(now)
        for aid, gw in gw_map.items():
            prev = live_map.get(aid)
            if prev is None or float(gw.get("ts") or 0.0) >= float(prev.get("ts") or 0.0):
                live_map[aid] = gw

        allowances_map = self._read_allowances_map(now)
        budgets = read_user_budgets(self.state_dir)

        candidate_ids: list[str] = []
        for item in AGENT_DISPLAY_CATALOG:
            aid = item["id"]
            if aid in live_map or (aid in allowances_map and allowances_map[aid].get("detected")) or aid in budgets:
                candidate_ids.append(aid)
        for aid in sorted(live_map):
            if aid not in candidate_ids:
                candidate_ids.append(aid)

        agents_out: list[dict[str, Any]] = []
        for aid in candidate_ids:
            meta = AGENT_META_BY_ID.get(aid, {"id": aid, "short": aid[:1].upper() or "?", "name": aid})
            live = live_map.get(aid, {})
            sub = allowances_map.get(aid, {})

            last_ts = float(live.get("ts") or 0.0)
            age_s = round(max(0.0, now - last_ts), 1) if last_ts > 0 else None
            raw_last_tps = round(_safe_float(live.get("tps")), 1)
            streaming = bool(live.get("streaming"))
            recently_active = age_s is not None and age_s <= ACTIVE_WINDOW_SECONDS and raw_last_tps > 0.0
            current_tps = raw_last_tps if recently_active else 0.0
            active = recently_active or streaming

            # Quota ring calibration: official rate-limit % -> user 5h token budget -> honest usage-only.
            raw_windows = sub.get("windows")
            win_map: dict[str, dict[str, Any]] = {}
            if isinstance(raw_windows, list):
                for item in raw_windows:
                    if isinstance(item, dict) and item.get("label"):
                        win_map[str(item["label"])] = item
            elif isinstance(raw_windows, dict):
                for k, item in raw_windows.items():
                    if isinstance(item, dict):
                        win_map[str(k)] = item
            win_5h = win_map.get("5h", {})
            win_7d = win_map.get("7d", {})

            used_5h = _safe_int(sub.get("used_5h_tokens") or win_5h.get("used"))
            used_7d = _safe_int(sub.get("used_7d_tokens") or win_7d.get("used"))
            quota_window = None
            resets_in_s = None
            remaining_pct: float | None = None
            used_pct: float | None = None
            quota_mode = "usage_only"
            user_budget = budgets.get(aid)

            # Check allowance windows first for official remaining percentage.
            for label, win in (("5h", win_5h), ("7d", win_7d)):
                deadline = _safe_float(win.get("resets_at"))
                if win.get("expired") or 0 < deadline <= now:
                    continue
                rem = win.get("remaining_pct")
                if isinstance(rem, (int, float)) and not isinstance(rem, bool) and 0.0 <= float(rem) <= 100.0:
                    remaining_pct = round(float(rem), 1)
                    used_pct = round(max(0.0, min(100.0, 100.0 - remaining_pct)), 1)
                else:
                    pct = win.get("used_pct")
                    if not isinstance(pct, (int, float)) or isinstance(pct, bool) or not 0.0 <= float(pct) <= 100.0:
                        continue
                    used_pct = round(float(pct), 1)
                    remaining_pct = round(max(0.0, min(100.0, 100.0 - used_pct)), 1)
                quota_mode = "verified"
                quota_window = label
                # The collector caches allowance snapshots. Keep the clock and
                # the ring on the same window, even across a 5h -> 7d fallback.
                if deadline > 0:
                    resets_in_s = max(0, round(deadline - now))
                else:
                    resets_in_s = max(0, _safe_int(win.get("resets_in_s")))
                break

            if remaining_pct is None and user_budget and user_budget > 0:
                used_pct = round(min(100.0, (used_5h / float(user_budget)) * 100.0), 1)
                remaining_pct = round(max(0.0, 100.0 - used_pct), 1)
                quota_mode = "user_budget"
                quota_window = "5h"
                resets_in_s = max(0, _safe_int(win_5h.get("resets_in_s")))

            spark = self._record_sparkline(aid, now, current_tps)
            if not include_idle and not active:
                continue

            agents_out.append({
                "id": aid,
                "short": meta["short"],
                "name": meta["name"],
                "installed": bool(live.get("installed") or sub.get("detected")),
                "active": active,
                "streaming": streaming,
                "tps": current_tps,
                "last_tps": raw_last_tps,
                "last_output_tokens": _safe_int(live.get("output_tokens")),
                "last_input_tokens": _safe_int(live.get("input_tokens")),
                "last_delta_s": _safe_float(live.get("delta_s")),
                "model": str(live.get("model") or ""),
                "source": str(live.get("source") or ("allowances" if sub else "local")),
                "age_seconds": age_s,
                "remaining_pct": remaining_pct,
                "used_pct": used_pct,
                "quota_mode": quota_mode,
                "quota_window": quota_window,
                **({"rate_limit_reported_at": sub["rate_limit_reported_at"]}
                   if aid == "codex" and quota_mode == "verified" and "rate_limit_reported_at" in sub else {}),
                "budget_5h_tokens": user_budget,
                "used_5h_tokens": used_5h,
                "used_7d_tokens": used_7d,
                "resets_in_s": resets_in_s or None,
                "display_summary": str(sub.get("display_summary") or ""),
                "tone": _tone_for_remaining(remaining_pct),
                "sparkline": spark,
            })

        # Keep active/streaming agents visually prioritized while maintaining stable catalog order.
        order_index = {item["id"]: i for i, item in enumerate(AGENT_DISPLAY_CATALOG)}
        agents_out.sort(key=lambda a: (0 if a["active"] else 1, order_index.get(a["id"], 99), a["id"]))

        return {
            "ok": True,
            "ts": round(now, 3),
            "active_count": sum(1 for a in agents_out if a["active"]),
            "total_tps": round(sum(a["tps"] for a in agents_out), 1),
            "agents": agents_out,
        }


def handle_telemetry_http(server: Any, actor: str, method: str, path: str, data: dict[str, Any] | None) -> dict[str, Any]:
    """HTTP router for `/api/telemetry/live` and `/api/telemetry/budgets`."""
    server.store.check_access(actor)
    if getattr(server, "worker_only", False) or server.store.is_collaborator(actor):
        raise Fault(403, "实时遥测接口仅面向本机协作台成员")
    verb = str(method or "").upper()

    if path == "/api/telemetry/live":
        if verb != "GET":
            raise Fault(405, "仅支持 GET 获取实时速率遥测")
        collector = getattr(server, "live_telemetry", None)
        if collector is None:
            collector = LiveTelemetryCollector(server.state)
            server.live_telemetry = collector
        return collector.snapshot()

    if path == "/api/telemetry/budgets":
        if actor != server.store.owner_id:
            raise Fault(403, "仅机主可配置周期额度参考上限")
        if verb == "GET":
            return {"ok": True, "budgets": read_user_budgets(server.state)}
        if verb == "POST":
            body = data if isinstance(data, dict) else {}
            agent_id = str(body.get("agent_id") or body.get("id") or "").strip()
            raw_budget = body.get("budget_5h_tokens")
            if raw_budget is not None and not isinstance(raw_budget, (int, float)):
                raise Fault(400, "budget_5h_tokens 须为整数或 null")
            budgets = write_user_budget(
                server.state,
                agent_id,
                None if raw_budget is None else int(raw_budget),
            )
            return {"ok": True, "budgets": budgets}
        raise Fault(405, "仅支持 GET 或 POST 配置额度参考上限")

    raise Fault(404, "找不到该遥测接口路径")
