"""Thread-safe SQLite usage and request ledger for the Avalon model gateway.

Records token counts, latency, TTFT, TPS, estimated cost, failover hops, and
optional Avalon roundtable/handoff correlation headers. Never stores prompts,
responses, or credentials.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import math
from pathlib import Path
import json
import sqlite3
import threading

from .sqlite_compat import configure_connection


SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    alias TEXT NOT NULL,
    model TEXT NOT NULL,
    upstream_name TEXT NOT NULL,
    protocol TEXT NOT NULL,
    agent TEXT NOT NULL,
    status INTEGER NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    ttft_ms REAL NOT NULL DEFAULT 0.0,
    tps REAL NOT NULL DEFAULT 0.0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    failover_hops INTEGER NOT NULL DEFAULT 0,
    roundtable_id TEXT NOT NULL DEFAULT '',
    handoff_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS request_quality (
    request_id INTEGER PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    is_probe INTEGER NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_requests_timestamp ON requests(timestamp);
CREATE INDEX IF NOT EXISTS idx_requests_alias ON requests(alias);
CREATE INDEX IF NOT EXISTS idx_requests_model ON requests(model);
CREATE INDEX IF NOT EXISTS idx_requests_agent ON requests(agent);
"""


def sanitize_tag(value, max_len=128):
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value.strip() if 32 <= ord(ch) < 127)
    return cleaned[:max_len]


def extract_agent_name(headers):
    if not headers:
        return "unknown"
    lowered = {str(k).lower(): str(v) for k, v in headers.items() if v is not None}
    for key in ("x-avalon-agent", "x-agent", "x-client-name"):
        if lowered.get(key):
            tag = sanitize_tag(lowered[key], 64)
            if tag:
                return tag
    ua = sanitize_tag(lowered.get("user-agent", ""), 64)
    if ua:
        return ua.split("/", 1)[0].split(" ", 1)[0] or "unknown"
    return "unknown"


def extract_correlation_headers(headers):
    if not headers:
        return "", ""
    lowered = {str(k).lower(): str(v) for k, v in headers.items() if v is not None}
    rt_id = sanitize_tag(lowered.get("x-avalon-roundtable", ""), 128)
    ho_id = sanitize_tag(lowered.get("x-avalon-handoff", ""), 128)
    return rt_id, ho_id


def _safe_nonneg_int(value):
    """Parse a finite non-negative integer; returns (int_value, malformed)."""
    if value is None:
        return 0, False
    if isinstance(value, bool):
        return 0, True
    if isinstance(value, int):
        return (value, False) if value >= 0 else (0, True)
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return 0, True
        return int(value), False
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0, True
    return (parsed, False) if parsed >= 0 else (0, True)


def clamp_reported_usage(
    reported_prompt_tokens,
    reported_completion_tokens,
    *,
    request_bytes=0,
    response_bytes=0,
    request_max_tokens=None,
    cached_tokens=0,
    cache_creation_tokens=0,
    thinking_tokens=0,
    anomaly_factor=4.0,
):
    """Validate and clamp upstream-reported usage against physical byte bounds.

    Defends against malicious or buggy upstreams fabricating huge token counts
    (> 4x physical UTF-8 byte estimate) to poison budgets or trip global fuses,
    as well as silent zero-reporting on non-empty responses.
    """
    req_b = max(0, int(request_bytes or 0))
    resp_b = max(0, int(response_bytes or 0))
    est_in = max(1, (req_b + 1) // 2) if req_b > 0 else 0
    est_out = max(1, (resp_b + 1) // 2) if resp_b > 0 else 0

    rep_in, bad_in = _safe_nonneg_int(reported_prompt_tokens)
    rep_out, bad_out = _safe_nonneg_int(reported_completion_tokens)
    rep_cached, bad_cached = _safe_nonneg_int(cached_tokens)
    rep_create, bad_create = _safe_nonneg_int(cache_creation_tokens)
    rep_think, bad_think = _safe_nonneg_int(thinking_tokens)

    factor = max(1.0, float(anomaly_factor or 4.0))
    anomalous = any((bad_in, bad_out, bad_cached, bad_create, bad_think))
    reasons = []
    if anomalous:
        reasons.append("malformed_usage_field")

    if est_in > 0 and rep_in > int(est_in * factor) + 4096:
        anomalous = True
        reasons.append("prompt_tokens_exceeds_4x_estimate")

    max_tok_int = None
    if request_max_tokens is not None and not isinstance(request_max_tokens, bool):
        try:
            cand = int(request_max_tokens)
            if cand > 0:
                max_tok_int = cand
        except (TypeError, ValueError):
            pass

    if est_out > 0:
        out_bound = int(est_out * factor) + 1024
        if max_tok_int is not None:
            out_bound = max(out_bound, max_tok_int * 2)
        if rep_out > out_bound:
            anomalous = True
            reasons.append("completion_tokens_exceeds_4x_estimate")
    elif max_tok_int is not None and rep_out > max_tok_int * 2 + 1024:
        anomalous = True
        reasons.append("completion_tokens_exceeds_max_tokens")

    if resp_b >= 64 and rep_out == 0:
        anomalous = True
        reasons.append("zero_completion_on_nonempty_response")

    if anomalous:
        clamped_in = est_in if est_in > 0 else min(rep_in, 4096)
        if est_out > 0:
            clamped_out = min(est_out, max_tok_int) if max_tok_int is not None else est_out
        else:
            clamped_out = min(rep_out, max_tok_int or 4096)
        clamped_cached = min(rep_cached, clamped_in)
        clamped_create = min(rep_create, clamped_in)
        clamped_think = min(rep_think, clamped_out)
    else:
        clamped_in = rep_in
        clamped_out = rep_out
        clamped_cached = min(rep_cached, clamped_in) if clamped_in > 0 else 0
        clamped_create = min(rep_create, clamped_in) if clamped_in > 0 else rep_create
        clamped_think = rep_think

    return {
        "prompt_tokens": clamped_in,
        "completion_tokens": clamped_out,
        "cached_tokens": clamped_cached,
        "cache_creation_tokens": clamped_create,
        "thinking_tokens": clamped_think,
        "anomalous": anomalous,
        "reason": ",".join(reasons),
        "estimated_prompt_tokens": est_in,
        "estimated_completion_tokens": est_out,
    }


def estimate_cost_usd(
    prompt_tokens,
    completion_tokens,
    cached_tokens=0,
    *,
    input_cost_per_mtok=None,
    output_cost_per_mtok=None,
    cached_cost_per_mtok=None,
    cache_creation_tokens=0,
    cache_creation_1h_tokens=0,
    cache_creation_multiplier=1.25,
    cache_creation_cost_per_mtok=None,
    thinking_tokens=0,
    thinking_cost_per_mtok=None,
    tiered_pricing_threshold=None,
    tiered_input_multiplier=2.0,
    tiered_output_multiplier=1.5,
    partial_stream_bytes=0,
    partial_retry_input_bytes=0,
):
    in_rate = float(input_cost_per_mtok or 0.0)
    out_rate = float(output_cost_per_mtok or 0.0)
    if in_rate <= 0.0 and out_rate <= 0.0:
        return 0.0

    p_tok, _ = _safe_nonneg_int(prompt_tokens)
    c_tok, _ = _safe_nonneg_int(completion_tokens)
    cache_raw, _ = _safe_nonneg_int(cached_tokens)
    create_5m, _ = _safe_nonneg_int(cache_creation_tokens)
    create_1h, _ = _safe_nonneg_int(cache_creation_1h_tokens)
    think_tok, _ = _safe_nonneg_int(thinking_tokens)

    # Interrupted SSE stream retry compensation: never record $0.00 after bytes flew.
    in_bytes, _ = _safe_nonneg_int(partial_retry_input_bytes)
    out_bytes, _ = _safe_nonneg_int(partial_stream_bytes)
    if p_tok == 0 and in_bytes > 0:
        p_tok = max(1, (in_bytes + 1) // 2)
    if c_tok == 0 and out_bytes > 0:
        c_tok = max(1, (out_bytes + 1) // 2)

    cache_tok = max(0, min(p_tok, cache_raw)) if p_tok > 0 else 0
    total_input_for_tier = max(p_tok, cache_tok + create_5m + create_1h)
    uncached_p = max(0, p_tok - cache_tok - create_5m - create_1h)

    eff_in_rate = in_rate
    eff_out_rate = out_rate
    if tiered_pricing_threshold is not None and not isinstance(tiered_pricing_threshold, bool):
        threshold = max(0, int(tiered_pricing_threshold))
        if threshold > 0 and total_input_for_tier > threshold:
            eff_in_rate = in_rate * max(1.0, float(tiered_input_multiplier))
            eff_out_rate = out_rate * max(1.0, float(tiered_output_multiplier))

    if cached_cost_per_mtok is not None:
        cache_rate = float(cached_cost_per_mtok)
        if tiered_pricing_threshold is not None and total_input_for_tier > int(tiered_pricing_threshold):
            cache_rate = cache_rate * max(1.0, float(tiered_input_multiplier))
    else:
        cache_rate = eff_in_rate * 0.25

    if cache_creation_cost_per_mtok is not None:
        create_5m_rate = float(cache_creation_cost_per_mtok)
    else:
        create_5m_rate = eff_in_rate * max(1.0, float(cache_creation_multiplier))
    create_1h_rate = eff_in_rate * 2.0

    think_rate = float(thinking_cost_per_mtok) if thinking_cost_per_mtok is not None else eff_out_rate

    cost = (
        uncached_p * eff_in_rate
        + cache_tok * cache_rate
        + create_5m * create_5m_rate
        + create_1h * create_1h_rate
        + c_tok * eff_out_rate
        + think_tok * think_rate
    ) / 1_000_000.0
    return round(max(0.0, cost), 8)


def estimate_partial_stream_cost_usd(
    request_bytes,
    response_bytes,
    *,
    input_cost_per_mtok=None,
    output_cost_per_mtok=None,
    tiered_pricing_threshold=None,
    tiered_input_multiplier=2.0,
    tiered_output_multiplier=1.5,
):
    """Conservative cost estimate when an SSE stream disconnects or fails over mid-flight."""
    return estimate_cost_usd(
        0,
        0,
        input_cost_per_mtok=input_cost_per_mtok,
        output_cost_per_mtok=output_cost_per_mtok,
        tiered_pricing_threshold=tiered_pricing_threshold,
        tiered_input_multiplier=tiered_input_multiplier,
        tiered_output_multiplier=tiered_output_multiplier,
        partial_retry_input_bytes=request_bytes,
        partial_stream_bytes=response_bytes,
    )


@dataclass
class UsageRecord:
    alias: str
    model: str
    upstream_name: str
    protocol: str
    agent: str = "unknown"
    status: int = 200
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    estimated_cost_usd: float = 0.0
    ttft_ms: float = 0.0
    tps: float = 0.0
    latency_ms: float = 0.0
    failover_hops: int = 0
    roundtable_id: str = ""
    handoff_id: str = ""
    timestamp: str = ""
    id: int | None = None

    def to_dict(self):
        data = {
            "timestamp": self.timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "alias": self.alias,
            "model": self.model,
            "upstream_name": self.upstream_name,
            "protocol": self.protocol,
            "agent": self.agent or "unknown",
            "status": int(self.status),
            "prompt_tokens": max(0, int(self.prompt_tokens or 0)),
            "completion_tokens": max(0, int(self.completion_tokens or 0)),
            "cached_tokens": max(0, int(self.cached_tokens or 0)),
            "estimated_cost_usd": round(max(0.0, float(self.estimated_cost_usd or 0.0)), 8),
            "ttft_ms": round(max(0.0, float(self.ttft_ms or 0.0)), 2),
            "tps": round(max(0.0, float(self.tps or 0.0)), 2),
            "latency_ms": round(max(0.0, float(self.latency_ms or 0.0)), 2),
            "failover_hops": max(0, int(self.failover_hops or 0)),
            "roundtable_id": sanitize_tag(self.roundtable_id, 128),
            "handoff_id": sanitize_tag(self.handoff_id, 128),
        }
        if self.id is not None:
            data["id"] = self.id
        return data


class _MaterializedCursor:
    """In-memory materialized cursor returned by `_ShortLivedConnProxy.execute()`."""

    def __init__(self, rows, rowcount=-1):
        self._rows = list(rows)
        self._pos = 0
        self.rowcount = rowcount

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchmany(self, size=1):
        end = min(len(self._rows), self._pos + max(0, int(size)))
        batch = self._rows[self._pos:end]
        self._pos = end
        return batch

    def fetchall(self):
        rest = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rest

    def __iter__(self):
        while self._pos < len(self._rows):
            yield self._rows[self._pos]
            self._pos += 1


class _ShortLivedConnProxy:
    """Zero-handle-leak compatibility proxy for file-backed `UsageLedger._conn`."""

    def __init__(self, ledger):
        self._ledger = ledger

    def execute(self, sql, parameters=()):
        with self._ledger._connection(write=False) as conn:
            cur = conn.execute(sql, parameters)
            rows = cur.fetchall()
            rowcount = cur.rowcount
        return _MaterializedCursor(rows, rowcount=rowcount)

    def close(self):
        self._ledger.close()


class UsageLedger:
    """Thread-safe SQLite store for gateway request metrics and token usage."""

    def __init__(self, db_path=None):
        self._lock = threading.RLock()
        self.db_path = str(db_path) if db_path else ":memory:"
        self._is_memory = self.db_path == ":memory:" or self.db_path.startswith("file::memory:")
        self._closed = False
        self._mem_conn = None
        if not self._is_memory:
            target = Path(self.db_path)
            target.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if self._is_memory:
                conn = sqlite3.connect(
                    self.db_path,
                    timeout=10,
                    isolation_level=None,
                    check_same_thread=False,
                )
                try:
                    conn.row_factory = sqlite3.Row
                    configure_connection(
                        conn,
                        self.db_path,
                        timeout_ms=10000,
                        set_journal=False,
                        synchronous="NORMAL",
                    )
                    conn.executescript(SCHEMA)
                except BaseException:
                    conn.close()
                    raise
                self._mem_conn = conn
            else:
                with closing(self._open_file_connection(set_journal=True)) as conn:
                    conn.executescript(SCHEMA)

    @property
    def _conn(self):
        with self._lock:
            if self._closed:
                return None
            if self._is_memory:
                return self._mem_conn
            return _ShortLivedConnProxy(self)

    def _open_file_connection(self, *, set_journal=False):
        conn = sqlite3.connect(
            self.db_path,
            timeout=10,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.row_factory = sqlite3.Row
            configure_connection(
                conn,
                self.db_path,
                timeout_ms=10000,
                set_journal=set_journal,
                synchronous="NORMAL",
            )
            return conn
        except BaseException:
            conn.close()
            raise

    @contextmanager
    def _connection(self, *, write=False):
        with self._lock:
            if self._closed:
                raise RuntimeError("UsageLedger is closed")
            if self._is_memory:
                conn = self._mem_conn
                if conn is None:
                    raise RuntimeError("UsageLedger is closed")
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        yield conn
                        if conn.in_transaction:
                            conn.execute("COMMIT")
                    except BaseException:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        raise
                else:
                    yield conn
                return
            with closing(self._open_file_connection(set_journal=False)) as conn:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        yield conn
                        if conn.in_transaction:
                            conn.execute("COMMIT")
                    except BaseException:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        raise
                else:
                    yield conn

    def close(self):
        with self._lock:
            self._closed = True
            if self._mem_conn is not None:
                try:
                    if self._mem_conn.in_transaction:
                        self._mem_conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                self._mem_conn.close()
                self._mem_conn = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def record(self, entry, *, quality=None):
        if isinstance(entry, UsageRecord):
            item = entry.to_dict()
        elif isinstance(entry, dict):
            item = UsageRecord(
                alias=str(entry.get("alias") or ""),
                model=str(entry.get("model") or ""),
                upstream_name=str(entry.get("upstream_name") or ""),
                protocol=str(entry.get("protocol") or ""),
                agent=str(entry.get("agent") or "unknown"),
                status=int(entry.get("status") or 0),
                prompt_tokens=int(entry.get("prompt_tokens") or 0),
                completion_tokens=int(entry.get("completion_tokens") or 0),
                cached_tokens=int(entry.get("cached_tokens") or 0),
                estimated_cost_usd=float(entry.get("estimated_cost_usd") or 0.0),
                ttft_ms=float(entry.get("ttft_ms") or 0.0),
                tps=float(entry.get("tps") or 0.0),
                latency_ms=float(entry.get("latency_ms") or 0.0),
                failover_hops=int(entry.get("failover_hops") or 0),
                roundtable_id=str(entry.get("roundtable_id") or ""),
                handoff_id=str(entry.get("handoff_id") or ""),
                timestamp=str(entry.get("timestamp") or ""),
            ).to_dict()
        else:
            raise TypeError("UsageLedger.record expects a UsageRecord or dict")

        with self._connection(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO requests (
                    timestamp, alias, model, upstream_name, protocol, agent, status,
                    prompt_tokens, completion_tokens, cached_tokens, estimated_cost_usd,
                    ttft_ms, tps, latency_ms, failover_hops, roundtable_id, handoff_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item["timestamp"], item["alias"], item["model"], item["upstream_name"],
                    item["protocol"], item["agent"], item["status"],
                    item["prompt_tokens"], item["completion_tokens"], item["cached_tokens"],
                    item["estimated_cost_usd"], item["ttft_ms"], item["tps"],
                    item["latency_ms"], item["failover_hops"],
                    item["roundtable_id"], item["handoff_id"],
                ),
            )
            item["id"] = cur.lastrowid
            if quality is not None:
                conn.execute("INSERT INTO request_quality(request_id,is_probe,evidence) VALUES(?,?,?)",
                             (item["id"], int(bool(quality.get("probe"))),
                              json.dumps(quality, separators=(",", ":"), allow_nan=False)))
        return item

    def summary(self):
        with self._connection(write=False) as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_requests,
                    COALESCE(SUM(CASE WHEN status >= 200 AND status < 300 THEN 1 ELSE 0 END), 0) AS succeeded,
                    COALESCE(SUM(CASE WHEN status < 200 OR status >= 300 THEN 1 ELSE 0 END), 0) AS failed,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd,
                    COALESCE(AVG(CASE WHEN ttft_ms > 0 THEN ttft_ms END), 0.0) AS avg_ttft_ms,
                    COALESCE(AVG(CASE WHEN tps > 0 THEN tps END), 0.0) AS avg_tps,
                    COALESCE(AVG(CASE WHEN latency_ms > 0 THEN latency_ms END), 0.0) AS avg_latency_ms
                FROM requests
                """
            ).fetchone()
        return {
            "total_requests": int(row["total_requests"]),
            "succeeded": int(row["succeeded"]),
            "failed": int(row["failed"]),
            "prompt_tokens": int(row["prompt_tokens"]),
            "completion_tokens": int(row["completion_tokens"]),
            "cached_tokens": int(row["cached_tokens"]),
            "estimated_cost_usd": round(float(row["estimated_cost_usd"]), 6),
            "avg_ttft_ms": round(float(row["avg_ttft_ms"]), 1),
            "avg_tps": round(float(row["avg_tps"]), 1),
            "avg_latency_ms": round(float(row["avg_latency_ms"]), 1),
        }

    def breakdown(self, group_by):
        if group_by not in {"alias", "model", "agent"}:
            raise ValueError(f"unsupported usage breakdown column: {group_by}")
        with self._connection(write=False) as conn:
            rows = conn.execute(
                f"""
                SELECT
                    {group_by} AS bucket,
                    COUNT(*) AS requests,
                    COALESCE(SUM(CASE WHEN status >= 200 AND status < 300 THEN 1 ELSE 0 END), 0) AS succeeded,
                    COALESCE(SUM(CASE WHEN status < 200 OR status >= 300 THEN 1 ELSE 0 END), 0) AS failed,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd,
                    COALESCE(AVG(CASE WHEN ttft_ms > 0 THEN ttft_ms END), 0.0) AS avg_ttft_ms,
                    COALESCE(AVG(CASE WHEN tps > 0 THEN tps END), 0.0) AS avg_tps,
                    COALESCE(AVG(CASE WHEN latency_ms > 0 THEN latency_ms END), 0.0) AS avg_latency_ms
                FROM requests
                GROUP BY {group_by}
                ORDER BY requests DESC, bucket ASC
                """
            ).fetchall()
        out = {}
        for row in rows:
            out[row["bucket"]] = {
                "requests": int(row["requests"]),
                "succeeded": int(row["succeeded"]),
                "failed": int(row["failed"]),
                "prompt_tokens": int(row["prompt_tokens"]),
                "completion_tokens": int(row["completion_tokens"]),
                "cached_tokens": int(row["cached_tokens"]),
                "estimated_cost_usd": round(float(row["estimated_cost_usd"]), 6),
                "avg_ttft_ms": round(float(row["avg_ttft_ms"]), 1),
                "avg_tps": round(float(row["avg_tps"]), 1),
                "avg_latency_ms": round(float(row["avg_latency_ms"]), 1),
            }
        return out

    def recent(self, limit=50, *, alias=None, model=None, agent=None, include_probes=True):
        bounded = max(1, min(int(limit or 50), 200))
        clauses = []
        params = []
        if alias:
            clauses.append("alias = ?")
            params.append(str(alias))
        if model:
            clauses.append("model = ?")
            params.append(str(model))
        if not include_probes:
            clauses.append("COALESCE(q.is_probe, 0) = 0")
        if agent:
            clauses.append("agent = ?")
            params.append(str(agent))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(bounded)
        with self._connection(write=False) as conn:
            rows = conn.execute(
                f"""
                SELECT
                    id, timestamp, alias, model, upstream_name, protocol, agent, status,
                    prompt_tokens, completion_tokens, cached_tokens, estimated_cost_usd,
                    ttft_ms, tps, latency_ms, failover_hops, roundtable_id, handoff_id, q.evidence
                FROM requests LEFT JOIN request_quality q ON q.request_id = requests.id{where}
                ORDER BY id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "timestamp": r["timestamp"],
                "alias": r["alias"],
                "model": r["model"],
                "upstream_name": r["upstream_name"],
                "protocol": r["protocol"],
                "agent": r["agent"],
                "status": int(r["status"]),
                "prompt_tokens": int(r["prompt_tokens"]),
                "completion_tokens": int(r["completion_tokens"]),
                "cached_tokens": int(r["cached_tokens"]),
                "estimated_cost_usd": round(float(r["estimated_cost_usd"]), 6),
                "ttft_ms": round(float(r["ttft_ms"]), 1),
                "tps": round(float(r["tps"]), 1),
                "latency_ms": round(float(r["latency_ms"]), 1),
                "failover_hops": int(r["failover_hops"]),
                "roundtable_id": r["roundtable_id"],
                "handoff_id": r["handoff_id"],
                **self._quality_fields(r["evidence"]),
            }
            for r in rows
        ]

    @staticmethod
    def _quality_fields(evidence):
        if not evidence:
            return {}
        try:
            obj = json.loads(evidence)
        except (ValueError, RecursionError):
            return {}
        if not isinstance(obj, dict):
            return {}
        return {"quality": obj, "stripped_fields": obj.get("stripped", [])}

    def report(self, limit=50, *, alias=None, model=None, agent=None, include_probes=True):
        return {
            "usage_summary": self.summary(),
            "by_alias": self.breakdown("alias"),
            "by_model": self.breakdown("model"),
            "by_agent": self.breakdown("agent"),
            "recent": self.recent(limit, alias=alias, model=model, agent=agent, include_probes=include_probes),
        }
