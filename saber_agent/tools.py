"""RelayDesk loopback HTTP client and ADK FunctionTools for Saber Commander."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from datetime import datetime, timezone
import functools
import inspect
import json
import re
import sqlite3
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid

from .config import SaberConfig
from .core_memory import CoreMemoryStore
from .guardrails import (
    ACTIVE_EXECUTION_CONTEXT,
    ACTIVE_FIREWALL,
    GuardrailCircuitBreakerError,
    SkillManifest,
    redact_args_for_audit,
    redact_text_for_audit,
)
from .heartbeat import SaberHeartbeatEngine
from .skills_loader import SkillsRegistry
from .storage import AvalonSqliteMemoryService, CoordinationRunStore

DEFAULT_PEER_WAIT_SECONDS: float = 65.0
MAX_RELAY_RESPONSE_BYTES: int = 2 * 1024 * 1024  # 2 MiB
MAX_A2A_RESPONSE_BYTES: int = 512 * 1024  # 512 KiB
_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_path_segment(value: str, field_name: str) -> str:
    """Validate and URL-encode a single Relay path segment, blocking ?/#///.. route truncation."""
    raw = str(value or "").strip()
    if (
        not raw
        or ".." in raw
        or any(ch in raw for ch in ("/", "\\", "?", "#", "%", "\x00", "\r", "\n", " ", "\t"))
        or not _PATH_SEGMENT_RE.fullmatch(raw)
    ):
        raise ValueError(f"非法的路径参数 {field_name}（禁止包含 /、\\、?、#、% 或 ..）：{value!r}")
    return quote(raw, safe="")


class RelayError(RuntimeError):
    """Sanitized RelayDesk HTTP error (never contains bearer tokens)."""

    def __init__(self, status: int, message: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(f"Relay HTTP {status}: {message}")
        self.status = int(status)
        self.message = str(message)
        self.payload = payload or {}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


class RelayClient:
    """Loopback-only RelayDesk HTTP client reading Bearer tokens on demand without leaking secrets."""

    def __init__(self, config: SaberConfig) -> None:
        self._config = config
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    @property
    def base_url(self) -> str:
        return self._config.relay_url.rstrip("/")

    def _headers(self, *, json_body: bool = False, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        token = self._config.read_bearer_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if extra:
            headers.update(extra)
        return headers

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        query: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        raw_path = str(path or "")
        if any(ch in raw_path for ch in ("?", "#", "\x00", "\r", "\n")) or ".." in raw_path:
            raise ValueError(f"非法的请求路径（禁止 ?/#/.. 或控制字符）：{raw_path!r}")
        rel_path = "/" + raw_path.lstrip("/")
        url = f"{self.base_url}{rel_path}"
        if query:
            qs = urlencode({k: v for k, v in query.items() if v is not None and v != ""})
            if qs:
                url = f"{url}?{qs}"
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = Request(
            url,
            data=raw_body,
            headers=self._headers(json_body=(body is not None)),
            method=method.upper(),
        )
        effective_timeout = float(timeout if timeout is not None else self._config.relay_timeout_s)
        try:
            with self._opener.open(req, timeout=effective_timeout) as resp:
                raw_bytes = resp.read(MAX_RELAY_RESPONSE_BYTES + 1)
                if len(raw_bytes) > MAX_RELAY_RESPONSE_BYTES:
                    raise RelayError(502, "RelayDesk response exceeded size limit")
                raw = raw_bytes.decode("utf-8", errors="replace")
                if not raw.strip():
                    return {}
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {"data": parsed}
        except HTTPError as exc:
            err_body = ""
            payload: dict[str, Any] = {}
            try:
                err_body = exc.read(16_384).decode("utf-8", errors="replace")
                loaded = json.loads(err_body)
                if isinstance(loaded, dict):
                    payload = loaded
            except Exception:
                pass
            msg = str(payload.get("error") or payload.get("message") or exc.reason or f"HTTP {exc.code}")
            raise RelayError(exc.code, msg, payload) from None
        except (URLError, TimeoutError, OSError) as exc:
            raise RelayError(503, f"RelayDesk unreachable: {exc}") from None

    def open_sse(
        self,
        *,
        last_event_id: int | None = None,
        topics: list[str] | None = None,
        timeout: float = 35.0,
    ):
        """Open a streaming response to `/api/events/stream` on loopback."""
        query: dict[str, str] = {}
        if last_event_id is not None:
            query["last_event_id"] = str(int(last_event_id))
        if topics:
            query["topics"] = ",".join(topics)
        url = f"{self.base_url}/api/events/stream"
        if query:
            url = f"{url}?{urlencode(query)}"
        extra = {"Accept": "text/event-stream"}
        if last_event_id is not None:
            extra["Last-Event-ID"] = str(int(last_event_id))
        req = Request(url, headers=self._headers(json_body=False, extra=extra), method="GET")
        return self._opener.open(req, timeout=timeout)

    def get_me(self) -> dict[str, Any]:
        return self.request("GET", "/api/me")

    def list_threads(self) -> dict[str, Any]:
        return self.request("GET", "/api/threads")

    def get_thread(self, thread_id: str) -> dict[str, Any]:
        safe_tid = _validate_path_segment(thread_id, "thread_id")
        return self.request("GET", f"/api/threads/{safe_tid}")

    def post_message(
        self,
        thread_id: str,
        text: str,
        *,
        target: str | None = None,
        parent_id: str | None = None,
        key: str | None = None,
    ) -> dict[str, Any]:
        safe_tid = _validate_path_segment(thread_id, "thread_id")
        payload: dict[str, Any] = {
            "text": str(text).strip()[:7500],
            "key": key or f"saber-msg-{uuid.uuid4().hex[:12]}",
        }
        if target:
            payload["target"] = str(target).strip()[:128]
        if parent_id:
            payload["parent_id"] = str(parent_id).strip()[:128]
        return self.request("POST", f"/api/threads/{safe_tid}/messages", payload)

    def create_thread(self, *, title: str, scope: str, key: str | None = None) -> dict[str, Any]:
        return self.request(
            "POST",
            "/api/threads",
            {
                "title": str(title).strip()[:240],
                "scope": str(scope).strip()[:128],
                "key": key or f"saber-thread-{uuid.uuid4().hex[:12]}",
            },
        )

    def create_task(
        self,
        thread_id: str,
        *,
        target: str,
        goal: str,
        hint: str,
        acceptance: str,
        action: str = "plan",
        version: str = "saber-plan-v1",
        acceptor_id: str | None = None,
        context: str = "",
        key: str | None = None,
    ) -> dict[str, Any]:
        safe_tid = _validate_path_segment(thread_id, "thread_id")
        payload: dict[str, Any] = {
            "target": str(target).strip(),
            "goal": str(goal).strip()[:2000],
            "hint": str(hint).strip()[:2000] or "relay-sample",
            "acceptance": str(acceptance).strip()[:1000],
            "action": str(action).strip(),
            "version": str(version).strip()[:128],
            "key": key or f"saber-task-{uuid.uuid4().hex[:12]}",
        }
        if context:
            payload["context"] = str(context).strip()[:2000]
        if acceptor_id and acceptor_id != target:
            payload["acceptor_id"] = str(acceptor_id).strip()
        try:
            res = self.request("POST", f"/api/threads/{safe_tid}/tasks", payload)
            return {**res, "_effective_action": payload["action"], "_effective_version": payload["version"]}
        except RelayError as exc:
            # Backward-compatible fallback for relays that only accept action="inspect".
            if payload["action"] == "plan" and exc.status == 400:
                fallback_payload = dict(payload)
                fallback_payload["action"] = "inspect"
                fallback_payload["version"] = "saber-readonly-v1"
                fallback_payload["key"] = f"saber-task-fb-{uuid.uuid4().hex[:12]}"
                res = self.request("POST", f"/api/threads/{safe_tid}/tasks", fallback_payload)
                return {**res, "_effective_action": "inspect", "_effective_version": "saber-readonly-v1"}
            raise

    def accept_task(
        self,
        task_id: str,
        *,
        verdict: str = "verified",
        note: str = "",
        key: str | None = None,
    ) -> dict[str, Any]:
        safe_task = _validate_path_segment(task_id, "task_id")
        decision = "disputed" if str(verdict).strip().lower() == "disputed" else "verified"
        payload: dict[str, Any] = {
            "decision": decision,
            "key": key or f"saber-accept-{uuid.uuid4().hex[:12]}",
        }
        if note:
            payload["note"] = str(note).strip()[:2000]
        return self.request("POST", f"/api/tasks/{safe_task}/accept", payload)

    def create_roundtable(
        self,
        *,
        topic: str,
        participants: list[str],
        scope: str = "demo",
        mode: str = "autonomous",
        key: str | None = None,
    ) -> dict[str, Any]:
        clean_mode = mode if mode in {"manual", "autonomous"} else "autonomous"
        payload = {
            "topic": str(topic).strip()[:400],
            "scope": str(scope).strip()[:64],
            "participants": [str(p).strip() for p in participants if str(p).strip()],
            "mode": clean_mode,
            "key": key or f"saber-rt-{uuid.uuid4().hex[:12]}",
        }
        return self.request("POST", "/api/roundtables", payload)

    def issue_arbitration(
        self,
        roundtable_id: str,
        *,
        ruling_text: str,
        next_speaker: str = "",
        key: str | None = None,
    ) -> dict[str, Any]:
        safe_rt = _validate_path_segment(roundtable_id, "roundtable_id")
        req_key = key or f"saber-arb-{uuid.uuid4().hex[:12]}"
        # Prefer interject with explicit stance="arbitration" (v3.0 Facilitator contract).
        interject_body: dict[str, Any] = {
            "action": "steer",
            "text": str(ruling_text).strip()[:2000],
            "stance": "arbitration",
            "key": req_key,
        }
        if next_speaker:
            interject_body["next_speaker"] = str(next_speaker).strip()
        try:
            return self.request("POST", f"/api/roundtables/{safe_rt}/interject", interject_body)
        except RelayError as exc:
            if exc.status != 400:
                raise
        # Try turns endpoint with stance="arbitration".
        try:
            return self.request(
                "POST",
                f"/api/roundtables/{safe_rt}/turns",
                {
                    "text": str(ruling_text).strip()[:2000],
                    "stance": "arbitration",
                    "key": f"{req_key}-turn",
                },
            )
        except RelayError as exc:
            if exc.status != 400:
                raise
        # Legacy interject fallback without stance field.
        legacy_body: dict[str, Any] = {
            "action": "steer",
            "text": f"[仲裁裁决] {str(ruling_text).strip()[:1980]}",
            "key": f"{req_key}-legacy",
        }
        if next_speaker:
            legacy_body["next_speaker"] = str(next_speaker).strip()
        return self.request("POST", f"/api/roundtables/{safe_rt}/interject", legacy_body)

    def list_handoffs(self) -> dict[str, Any]:
        return self.request("GET", "/api/handoffs")

    def list_nodes(self) -> dict[str, Any]:
        return self.request("GET", "/api/nodes")

    def get_allowances(self, *, timeout: float | None = None) -> dict[str, Any]:
        return self.request("GET", "/api/allowances", timeout=timeout)

    def write_vault_doc(
        self,
        *,
        scope: str,
        project: str,
        title: str,
        content: str,
        kind: str = "handoff",
        doc_key: str = "",
        tags: list[str] | None = None,
        thread_id: str = "",
        summary: str = "",
        include_local_path: bool = False,
    ) -> dict[str, Any]:
        """Persist a handoff or long document into RelayDesk Vault (POST /api/vault/docs)."""
        payload: dict[str, Any] = {
            "scope": str(scope or self._config.default_scope).strip() or self._config.default_scope,
            "project": str(project or "general").strip()[:128] or "general",
            "title": str(title or "交接文档").strip()[:240],
            "content": str(content or ""),
            "kind": str(kind or "handoff").strip()[:48] or "handoff",
            "doc_key": str(doc_key or "").strip()[:128],
            "tags": [str(t).strip()[:48] for t in (tags or []) if str(t).strip()],
            "thread_id": str(thread_id or "").strip()[:128],
            "summary": str(summary or "").strip()[:600],
            "include_local_path": bool(include_local_path),
        }
        return self.request("POST", "/api/vault/docs", payload)

    def create_dispatch_envelope(
        self,
        *,
        thread_id: str = "",
        from_actor: str = "",
        target_actor: str,
        target_node_id: str = "",
        project_alias: str = "",
        vault_doc_id: str = "",
        vault_path: str = "",
        mirror_path: str = "",
        summary_160ch: str = "",
        pull_command: str = "",
        session_key: str = "",
    ) -> dict[str, Any]:
        """Dispatch a lightweight DispatchEnvelope to a desktop/local agent (POST /api/desktop/envelopes)."""
        payload: dict[str, Any] = {
            "thread_id": str(thread_id or "").strip()[:128],
            "from_actor": str(from_actor or self._config.actor).strip()[:128],
            "target_actor": str(target_actor or "").strip()[:128],
            "target_node_id": str(target_node_id or "").strip().lower()[:64],
            "project_alias": str(project_alias or "").strip()[:128],
            "vault_doc_id": str(vault_doc_id or "").strip()[:128],
            "vault_path": str(vault_path or "").strip()[:400],
            "mirror_path": str(mirror_path or "").strip()[:400],
            "summary_160ch": str(summary_160ch or "").strip()[:160],
            "pull_command": str(pull_command or "").strip()[:300],
            "session_key": str(session_key or "").strip()[:128],
        }
        return self.request("POST", "/api/desktop/envelopes", payload)

    def list_dispatch_envelopes(
        self,
        *,
        status: str = "ready",
        target_actor: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        return self.request(
            "GET",
            "/api/desktop/envelopes",
            query={
                "status": str(status or "").strip(),
                "target_actor": str(target_actor or "").strip(),
                "limit": max(1, min(int(limit or 20), 200)),
            },
        )

    def invite_participant(
        self,
        thread_id: str,
        target_spec: str,
        *,
        context_mode: str = "summary_and_vault",
    ) -> dict[str, Any]:
        safe_tid = _validate_path_segment(thread_id, "thread_id")
        return self.request(
            "POST",
            f"/api/threads/{safe_tid}/invite",
            {
                "target": str(target_spec or "").strip()[:128],
                "context_mode": str(context_mode or "summary_and_vault").strip()[:48],
            },
        )

    def delegate_node_command(
        self,
        node_id: str,
        *,
        prompt: str,
        scope: str = "demo",
        wait_seconds: float = DEFAULT_PEER_WAIT_SECONDS,
        hop_count: int | None = None,
        visited_nodes: list[str] | None = None,
        caller_tier: str = "",
    ) -> dict[str, Any]:
        safe_node = _validate_path_segment(node_id, "node_id")
        eff_wait = max(1.0, float(wait_seconds))
        eff_timeout = max(DEFAULT_PEER_WAIT_SECONDS, eff_wait + 10.0)
        body: dict[str, Any] = {
            "prompt": str(prompt).strip()[:2000],
            "scope": str(scope or "demo").strip() or "demo",
            "wait_seconds": eff_wait,
        }
        if hop_count is not None:
            body["hop_count"] = max(0, int(hop_count))
        if visited_nodes:
            body["visited_nodes"] = [str(n).strip().lower() for n in visited_nodes if str(n).strip()]
        if caller_tier:
            body["caller_tier"] = str(caller_tier).strip().lower()
        return self.request(
            "POST",
            f"/api/nodes/{safe_node}/command",
            body,
            timeout=eff_timeout,
        )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _summarize_tool_result(res: Any) -> str:
    if isinstance(res, dict):
        if res.get("error"):
            return redact_text_for_audit(str(res.get("error")), max_chars=200)
        compact: dict[str, Any] = {}
        for k in (
            "ok",
            "status",
            "decision",
            "thread_id",
            "task_id",
            "roundtable_id",
            "node_id",
            "count",
            "hits",
            "memory_id",
            "name",
            "verdict",
        ):
            if k in res and res[k] not in ("", None):
                compact[k] = res[k]
        if compact:
            return redact_text_for_audit(json.dumps(compact, ensure_ascii=False, separators=(",", ":")), max_chars=240)
    return redact_text_for_audit(str(res), max_chars=200)


@dataclass
class RunActionCollector:
    """Tracks side effects, tool trace timeline, and token usage during a single coordination run."""

    run_id: str = ""
    scope: str = "demo"
    thread_id: str = ""
    task_ids: list[str] = field(default_factory=list)
    roundtable_id: str = ""
    handoff_ids: list[str] = field(default_factory=list)
    ruling: str = ""
    human_gate_requested: bool = False
    human_gate_reason: str = ""
    remembered_explicitly: bool = False
    circuit_broken: bool = False
    circuit_break_reason: str = ""
    tokens_spent: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage_estimated: bool = True
    llm_calls: int = 0
    actions: list[dict[str, Any]] = field(default_factory=list)
    tool_trace: list[dict[str, Any]] = field(default_factory=list)

    def record(self, tool: str, ok: bool, detail: dict[str, Any]) -> None:
        self.actions.append({"tool": tool, "ok": bool(ok), **detail})

    def record_trace_step(
        self,
        *,
        tool: str,
        ok: bool,
        decision: str = "allow",
        duration_ms: int = 0,
        started_at: str = "",
        args_summary: str = "",
        result_summary: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        eff_decision = str(decision or "allow").strip().lower() or "allow"
        step_status = "ok" if ok else ("warn" if eff_decision == "human_gate" else "fail")
        entry: dict[str, Any] = {
            "step": len(self.tool_trace) + 1,
            "tool": str(tool),
            "ok": bool(ok),
            "status": step_status,
            "decision": eff_decision,
            "duration_ms": max(0, int(duration_ms)),
            "started_at": started_at or _utc_now(),
        }
        if args_summary:
            entry["args_summary"] = redact_text_for_audit(args_summary, max_chars=240)
        if result_summary:
            entry["result_summary"] = redact_text_for_audit(result_summary, max_chars=240)
        if error:
            entry["error"] = redact_text_for_audit(error, max_chars=240)
        self.tool_trace.append(entry)
        return entry

    def add_tokens(self, tokens: int) -> None:
        if isinstance(tokens, int) and tokens > 0:
            self.tokens_spent += tokens

    def add_usage(
        self,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        estimated: bool = True,
    ) -> None:
        p = max(0, int(prompt_tokens or 0))
        c = max(0, int(completion_tokens or 0))
        t = max(0, int(total_tokens or 0)) or (p + c)
        self.prompt_tokens += p
        self.completion_tokens += c
        if t > 0:
            self.tokens_spent += t
        if not estimated:
            self.usage_estimated = False

    def usage_dict(self, *, override_total: int | None = None) -> dict[str, Any]:
        total = max(
            int(override_total) if override_total is not None else 0,
            self.tokens_spent,
            self.prompt_tokens + self.completion_tokens,
        )
        p = self.prompt_tokens
        c = self.completion_tokens
        if total > 0 and p == 0 and c == 0:
            p = int(total * 0.65)
            c = max(0, total - p)
        return {
            "prompt_tokens": p,
            "completion_tokens": c,
            "total_tokens": total,
            "estimated": False if total == 0 else bool(self.usage_estimated),
            "llm_calls": int(self.llm_calls),
        }


ACTIVE_COLLECTOR: ContextVar[RunActionCollector | None] = ContextVar(
    "saber_active_run_collector", default=None
)


class ToolCircuitBreakerError(RuntimeError):
    """Raised when a Saber tool loop trips max_steps, duplicate-call, or control-abort breakers."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = str(error_code)
        self.message = str(message)


class ToolCircuitBreaker:
    """Thread-safe per-run circuit breaker enforcing max_steps and consecutive duplicate call limits."""

    def __init__(
        self,
        *,
        max_steps: int = 12,
        max_consecutive_duplicates: int = 2,
        should_abort: Callable[[], str | None] | None = None,
    ) -> None:
        self.max_steps = max(1, int(max_steps))
        self.max_consecutive_duplicates = max(1, int(max_consecutive_duplicates))
        self._should_abort = should_abort
        self._lock = threading.Lock()
        self.steps: int = 0
        self.last_signature: str = ""
        self.consecutive_count: int = 0
        self.tripped: bool = False
        self.trip_code: str = ""
        self.trip_reason: str = ""

    @staticmethod
    def _fingerprint(tool_name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
        payload = {"tool": tool_name, "args": list(args), "kwargs": kwargs}
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)

    def check_and_record(
        self,
        tool_name: str,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
    ) -> None:
        kw = dict(kwargs or {})
        abort_reason = self._should_abort() if callable(self._should_abort) else None
        with self._lock:
            if abort_reason:
                self._trip_locked("control_interrupted", abort_reason, tool_name)
            sig = self._fingerprint(tool_name, args, kw)
            if sig == self.last_signature:
                self.consecutive_count += 1
            else:
                self.last_signature = sig
                self.consecutive_count = 1
            if self.consecutive_count > self.max_consecutive_duplicates:
                self._trip_locked(
                    "duplicate_tool_call_breaker",
                    f"连续重复调用工具 `{tool_name}` 超过上限（{self.max_consecutive_duplicates} 次），断路器已中止循环",
                    tool_name,
                )
            self.steps += 1
            if self.steps > self.max_steps:
                self._trip_locked(
                    "max_steps_exceeded",
                    f"单次运行工具调用步数超过上限（{self.max_steps} 步），断路器已中止循环",
                    tool_name,
                )

    def _trip_locked(self, code: str, reason: str, tool_name: str) -> None:
        self.tripped = True
        self.trip_code = code
        self.trip_reason = reason
        col = ACTIVE_COLLECTOR.get()
        if col is not None:
            col.circuit_broken = True
            col.circuit_break_reason = reason
            col.record("circuit_breaker", False, {"code": code, "tool": tool_name, "reason": reason})
        raise ToolCircuitBreakerError(code, reason)


ACTIVE_TOOL_GUARD: ContextVar[ToolCircuitBreaker | None] = ContextVar(
    "saber_active_tool_guard", default=None
)

_SYNC_TOOL_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="saber-tool")


def _apply_pretool_firewall(
    tool_name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    started_at: str,
    args_summary: str,
) -> tuple[Any, dict[str, Any] | None]:
    """Enforce unified PreToolUseFirewall (and fallback ToolCircuitBreaker) across ALL engines."""
    firewall = ACTIVE_FIREWALL.get()
    if firewall is not None:
        decision = firewall.evaluate(tool_name, args, kwargs)
        if not decision.allowed:
            col = ACTIVE_COLLECTOR.get()
            if decision.decision == "circuit_broken":
                if col is not None:
                    col.circuit_broken = True
                    col.circuit_break_reason = decision.reason
                    col.record(
                        "circuit_breaker",
                        False,
                        {"code": decision.code, "tool": tool_name, "reason": decision.reason},
                    )
                    col.record_trace_step(
                        tool=tool_name,
                        ok=False,
                        decision="circuit_broken",
                        duration_ms=0,
                        started_at=started_at,
                        args_summary=args_summary,
                        error=decision.reason,
                    )
                raise ToolCircuitBreakerError(decision.code or "circuit_broken", decision.reason)
            if decision.decision == "human_gate":
                if col is not None:
                    col.human_gate_requested = True
                    col.human_gate_reason = decision.reason
                    col.record(
                        "request_human_gate",
                        True,
                        {
                            "tool": tool_name,
                            "redline": decision.redline,
                            "reason": decision.reason,
                            "blocked_by_pretool": True,
                        },
                    )
                    col.record_trace_step(
                        tool=tool_name,
                        ok=False,
                        decision="human_gate",
                        duration_ms=0,
                        started_at=started_at,
                        args_summary=args_summary,
                        error=decision.reason,
                    )
                return firewall, decision.to_tool_error(tool_name)
            # Policy deny (trust tier / skill manifest)
            if col is not None:
                col.record(
                    tool_name,
                    False,
                    {"policy_denied": True, "error_code": decision.code, "error": decision.reason},
                )
                col.record_trace_step(
                    tool=tool_name,
                    ok=False,
                    decision="deny",
                    duration_ms=0,
                    started_at=started_at,
                    args_summary=args_summary,
                    error=decision.reason,
                )
            return firewall, decision.to_tool_error(tool_name)
        return firewall, None

    guard = ACTIVE_TOOL_GUARD.get()
    if guard is not None:
        guard.check_and_record(tool_name, args, kwargs)
    return None, None


def _record_tool_failure(
    tool_name: str,
    firewall: Any,
    *,
    error_code: str,
    msg: str,
    retryable: bool,
    dur_ms: int,
    started_at: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    args_summary: str,
) -> dict[str, Any]:
    """Record a structured tool execution failure into firewall & collector without leaking crashes."""
    col = ACTIVE_COLLECTOR.get()
    if firewall is not None:
        try:
            firewall.record_execution_result(
                tool_name, ok=False, duration_ms=dur_ms, args=args, kwargs=kwargs, reason=msg
            )
        except GuardrailCircuitBreakerError as cb_exc:
            if col is not None:
                col.circuit_broken = True
                col.circuit_break_reason = cb_exc.message
                col.record(
                    "circuit_breaker",
                    False,
                    {"code": cb_exc.error_code, "tool": tool_name, "reason": cb_exc.message},
                )
            raise ToolCircuitBreakerError(cb_exc.error_code, cb_exc.message) from cb_exc
    if col is not None:
        col.record(tool_name, False, {"error_code": error_code, "error": msg})
        col.record_trace_step(
            tool=tool_name,
            ok=False,
            decision="allow",
            duration_ms=dur_ms,
            started_at=started_at,
            args_summary=args_summary,
            error=msg,
        )
    return {"ok": False, "error_code": error_code, "retryable": retryable, "error": msg}


def wrap_tool_async(
    fn: Callable[..., dict[str, Any]],
    *,
    timeout_s: float = 20.0,
) -> Callable[..., Any]:
    """Wrap a blocking sync Saber tool into a non-blocking async tool with PreToolUse firewall + trace."""
    effective_timeout = max(0.05, float(timeout_s))

    @functools.wraps(fn)
    async def _async_tool(*args: Any, **kwargs: Any) -> dict[str, Any]:
        started_at = _utc_now()
        _, args_summary = redact_args_for_audit(args, kwargs, max_chars=240)
        firewall, blocked_res = _apply_pretool_firewall(
            fn.__name__, args, kwargs, started_at=started_at, args_summary=args_summary
        )
        if blocked_res is not None:
            return blocked_res

        t0 = time.perf_counter()
        try:
            res = await asyncio.wait_for(
                asyncio.to_thread(fn, *args, **kwargs),
                timeout=effective_timeout,
            )
            dur_ms = int((time.perf_counter() - t0) * 1000)
            res_ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
            err_msg = str(res.get("error") or "") if isinstance(res, dict) and not res_ok else ""
            col = ACTIVE_COLLECTOR.get()
            if firewall is not None:
                try:
                    firewall.record_execution_result(
                        fn.__name__, ok=res_ok, duration_ms=dur_ms, args=args, kwargs=kwargs, reason=err_msg
                    )
                except GuardrailCircuitBreakerError as cb_exc:
                    if col is not None:
                        col.circuit_broken = True
                        col.circuit_break_reason = cb_exc.message
                    raise ToolCircuitBreakerError(cb_exc.error_code, cb_exc.message) from cb_exc
            if col is not None:
                col.record_trace_step(
                    tool=fn.__name__,
                    ok=res_ok,
                    decision="allow",
                    duration_ms=dur_ms,
                    started_at=started_at,
                    args_summary=args_summary,
                    result_summary=_summarize_tool_result(res),
                    error=err_msg,
                )
            return res
        except (ToolCircuitBreakerError, asyncio.CancelledError):
            raise
        except GuardrailCircuitBreakerError as cb_exc:
            col = ACTIVE_COLLECTOR.get()
            if col is not None:
                col.circuit_broken = True
                col.circuit_break_reason = cb_exc.message
            raise ToolCircuitBreakerError(cb_exc.error_code, cb_exc.message) from cb_exc
        except asyncio.TimeoutError:
            dur_ms = int((time.perf_counter() - t0) * 1000)
            msg = f"工具 `{fn.__name__}` 执行超时（>{effective_timeout:.1f}s）"
            return _record_tool_failure(
                fn.__name__,
                firewall,
                error_code="tool_timeout",
                msg=msg,
                retryable=True,
                dur_ms=dur_ms,
                started_at=started_at,
                args=args,
                kwargs=kwargs,
                args_summary=args_summary,
            )
        except sqlite3.Error as exc:
            dur_ms = int((time.perf_counter() - t0) * 1000)
            msg = f"工具 `{fn.__name__}` 数据库暂不可用：{type(exc).__name__}"
            return _record_tool_failure(
                fn.__name__,
                firewall,
                error_code="sqlite_error",
                msg=msg,
                retryable=True,
                dur_ms=dur_ms,
                started_at=started_at,
                args=args,
                kwargs=kwargs,
                args_summary=args_summary,
            )
        except ValueError as exc:
            dur_ms = int((time.perf_counter() - t0) * 1000)
            return _record_tool_failure(
                fn.__name__,
                firewall,
                error_code="invalid_argument",
                msg=str(exc),
                retryable=False,
                dur_ms=dur_ms,
                started_at=started_at,
                args=args,
                kwargs=kwargs,
                args_summary=args_summary,
            )
        except Exception as exc:
            dur_ms = int((time.perf_counter() - t0) * 1000)
            safe_detail = redact_text_for_audit(str(exc), max_chars=240)
            msg = f"工具 `{fn.__name__}` 执行异常（{type(exc).__name__}）：{safe_detail or 'internal error'}"
            return _record_tool_failure(
                fn.__name__,
                firewall,
                error_code="tool_execution_error",
                msg=msg,
                retryable=False,
                dur_ms=dur_ms,
                started_at=started_at,
                args=args,
                kwargs=kwargs,
                args_summary=args_summary,
            )

    _async_tool.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]
    _async_tool._saber_guarded = True  # type: ignore[attr-defined]
    return _async_tool


def wrap_tool_sync(
    fn: Callable[..., dict[str, Any]],
    *,
    timeout_s: float = 20.0,
) -> Callable[..., dict[str, Any]]:
    """Wrap a sync Saber tool with PreToolUse firewall, bounded timeout, trace, and structured error capture."""
    effective_timeout = max(0.05, float(timeout_s))

    @functools.wraps(fn)
    def _sync_tool(*args: Any, **kwargs: Any) -> dict[str, Any]:
        started_at = _utc_now()
        _, args_summary = redact_args_for_audit(args, kwargs, max_chars=240)
        firewall, blocked_res = _apply_pretool_firewall(
            fn.__name__, args, kwargs, started_at=started_at, args_summary=args_summary
        )
        if blocked_res is not None:
            return blocked_res

        t0 = time.perf_counter()
        ctx = copy_context()
        fut = _SYNC_TOOL_POOL.submit(ctx.run, fn, *args, **kwargs)
        try:
            res = fut.result(timeout=effective_timeout)
            dur_ms = int((time.perf_counter() - t0) * 1000)
            res_ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
            err_msg = str(res.get("error") or "") if isinstance(res, dict) and not res_ok else ""
            col = ACTIVE_COLLECTOR.get()
            if firewall is not None:
                try:
                    firewall.record_execution_result(
                        fn.__name__, ok=res_ok, duration_ms=dur_ms, args=args, kwargs=kwargs, reason=err_msg
                    )
                except GuardrailCircuitBreakerError as cb_exc:
                    if col is not None:
                        col.circuit_broken = True
                        col.circuit_break_reason = cb_exc.message
                    raise ToolCircuitBreakerError(cb_exc.error_code, cb_exc.message) from cb_exc
            if col is not None:
                col.record_trace_step(
                    tool=fn.__name__,
                    ok=res_ok,
                    decision="allow",
                    duration_ms=dur_ms,
                    started_at=started_at,
                    args_summary=args_summary,
                    result_summary=_summarize_tool_result(res),
                    error=err_msg,
                )
            return res
        except ToolCircuitBreakerError:
            raise
        except GuardrailCircuitBreakerError as cb_exc:
            col = ACTIVE_COLLECTOR.get()
            if col is not None:
                col.circuit_broken = True
                col.circuit_break_reason = cb_exc.message
            raise ToolCircuitBreakerError(cb_exc.error_code, cb_exc.message) from cb_exc
        except FutureTimeoutError:
            fut.cancel()
            dur_ms = int((time.perf_counter() - t0) * 1000)
            msg = f"工具 `{fn.__name__}` 执行超时（>{effective_timeout:.1f}s）"
            return _record_tool_failure(
                fn.__name__,
                firewall,
                error_code="tool_timeout",
                msg=msg,
                retryable=True,
                dur_ms=dur_ms,
                started_at=started_at,
                args=args,
                kwargs=kwargs,
                args_summary=args_summary,
            )
        except sqlite3.Error as exc:
            dur_ms = int((time.perf_counter() - t0) * 1000)
            msg = f"工具 `{fn.__name__}` 数据库暂不可用：{type(exc).__name__}"
            return _record_tool_failure(
                fn.__name__,
                firewall,
                error_code="sqlite_error",
                msg=msg,
                retryable=True,
                dur_ms=dur_ms,
                started_at=started_at,
                args=args,
                kwargs=kwargs,
                args_summary=args_summary,
            )
        except ValueError as exc:
            dur_ms = int((time.perf_counter() - t0) * 1000)
            return _record_tool_failure(
                fn.__name__,
                firewall,
                error_code="invalid_argument",
                msg=str(exc),
                retryable=False,
                dur_ms=dur_ms,
                started_at=started_at,
                args=args,
                kwargs=kwargs,
                args_summary=args_summary,
            )
        except Exception as exc:
            dur_ms = int((time.perf_counter() - t0) * 1000)
            safe_detail = redact_text_for_audit(str(exc), max_chars=240)
            msg = f"工具 `{fn.__name__}` 执行异常（{type(exc).__name__}）：{safe_detail or 'internal error'}"
            return _record_tool_failure(
                fn.__name__,
                firewall,
                error_code="tool_execution_error",
                msg=msg,
                retryable=False,
                dur_ms=dur_ms,
                started_at=started_at,
                args=args,
                kwargs=kwargs,
                args_summary=args_summary,
            )

    _sync_tool.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]
    _sync_tool._saber_guarded = True  # type: ignore[attr-defined]
    return _sync_tool


def build_saber_tools(
    *,
    config: SaberConfig,
    relay: RelayClient,
    memory_service: AvalonSqliteMemoryService,
    run_store: CoordinationRunStore,
    core_memory: CoreMemoryStore | None = None,
    skills_registry: SkillsRegistry | None = None,
    heartbeat_engine: SaberHeartbeatEngine | None = None,
) -> list[Callable[..., dict[str, Any]]]:
    """Build the bound Python FunctionTools registered on Saber's ADK LlmAgent."""
    resolved_core_memory = core_memory or getattr(memory_service, "core_memory", None)
    resolved_skills = skills_registry or SkillsRegistry(
        repo_root=config.workspace_root,
        state_dir=config.state_dir,
    )

    def _collector() -> RunActionCollector | None:
        return ACTIVE_COLLECTOR.get()

    def inspect_roster_and_threads(scope: str = "demo") -> dict[str, Any]:
        """List live online Avalon agents and recent threads visible to Saber in the given scope."""
        eff_scope = str(scope or config.default_scope).strip() or config.default_scope
        members: list[dict[str, Any]] = []
        threads: list[dict[str, Any]] = []
        errors: list[str] = []

        try:
            me = relay.get_me()
            raw_members = me.get("members") or []
            if isinstance(raw_members, list):
                for item in raw_members:
                    if not isinstance(item, dict):
                        continue
                    item_scopes = item.get("scopes")
                    if item_scopes and eff_scope not in item_scopes:
                        continue
                    members.append(
                        {
                            "id": item.get("id"),
                            "name": item.get("name", item.get("id")),
                            "role": item.get("role", "agent"),
                            "recent": bool(item.get("recent", False)),
                            "online": bool(item.get("recent", item.get("online", False))),
                            "location": item.get("location", ""),
                        }
                    )
        except RelayError as exc:
            errors.append(f"/api/me: {exc.message}")

        try:
            th_res = relay.list_threads()
            raw_threads = th_res.get("threads") or []
            if isinstance(raw_threads, list):
                for th in raw_threads[:32]:
                    if not isinstance(th, dict):
                        continue
                    if th.get("scope") and th.get("scope") != eff_scope:
                        continue
                    threads.append(
                        {
                            "id": th.get("id"),
                            "title": th.get("title", ""),
                            "scope": th.get("scope", eff_scope),
                            "actor": th.get("actor", ""),
                        }
                    )
        except RelayError as exc:
            errors.append(f"/api/threads: {exc.message}")

        nodes: list[dict[str, Any]] = []
        try:
            nodes_res = relay.list_nodes()
            raw_nodes = nodes_res.get("nodes") or []
            if isinstance(raw_nodes, list):
                for item in raw_nodes[:32]:
                    if not isinstance(item, dict):
                        continue
                    nodes.append({
                        "node_id": item.get("node_id", ""),
                        "form_id": item.get("form_id", ""),
                        "form_name": item.get("form_name", ""),
                        "display_name": item.get("display_name", ""),
                        "role": item.get("role", "spoke"),
                        "status": item.get("status", "offline"),
                        "saber_a2a_url": item.get("saber_a2a_url", ""),
                        "local_agent_count": item.get("local_agent_count", 0),
                    })
        except RelayError:
            # Older relays without /api/nodes remain fully compatible.
            pass

        ok = len(errors) == 0 or bool(members or threads)
        result: dict[str, Any] = {
            "ok": ok,
            "scope": eff_scope,
            "members": members,
            "threads": threads,
            "nodes": nodes,
        }
        if errors:
            result["warnings"] = errors
        col = _collector()
        if col is not None:
            col.record(
                "inspect_roster_and_threads",
                ok,
                {"scope": eff_scope, "member_count": len(members), "thread_count": len(threads)},
            )
        return result

    def create_and_dispatch_plan(
        title: str,
        target_agent: str,
        goal: str,
        scope: str = "demo",
        project_hint: str = "relay-sample",
        acceptance: str = "返回只读调研结论与校验摘要",
        thread_id: str = "",
    ) -> dict[str, Any]:
        """Create a Relay thread as Saber (if thread_id is empty) and dispatch a bounded plan task with Saber as acceptor."""
        eff_scope = str(scope or config.default_scope).strip() or config.default_scope
        target = str(target_agent or "").strip()
        if not target:
            return {"ok": False, "error": "target_agent 不能为空"}
        if target == config.actor:
            return {"ok": False, "error": "Saber 不能给自己派发并自我验收"}

        col = _collector()
        resolved_thread = str(thread_id or "").strip()
        try:
            if not resolved_thread:
                th = relay.create_thread(title=title or f"Saber 统筹：{goal[:48]}", scope=eff_scope)
                resolved_thread = str(th.get("id") or "")
            task_res = relay.create_task(
                resolved_thread,
                target=target,
                goal=goal,
                hint=project_hint or "relay-sample",
                acceptance=acceptance or "返回只读调研结论与校验摘要",
                action="plan",
                version="saber-plan-v1",
                acceptor_id=config.actor,
            )
            task_id = str(task_res.get("id") or "")
            eff_action = str(task_res.get("_effective_action") or "plan")
            eff_version = str(task_res.get("_effective_version") or "saber-plan-v1")
            if col is not None:
                if resolved_thread and not col.thread_id:
                    col.thread_id = resolved_thread
                if task_id and task_id not in col.task_ids:
                    col.task_ids.append(task_id)
                col.record(
                    "create_and_dispatch_plan",
                    True,
                    {
                        "thread_id": resolved_thread,
                        "task_id": task_id,
                        "target_agent": target,
                        "action": eff_action,
                        "acceptor_id": config.actor,
                    },
                )
            return {
                "ok": True,
                "thread_id": resolved_thread,
                "task_id": task_id,
                "target_agent": target,
                "action": eff_action,
                "version": eff_version,
                "acceptor_id": config.actor,
            }
        except (RelayError, ValueError) as exc:
            status = exc.status if isinstance(exc, RelayError) else 400
            msg = exc.message if isinstance(exc, RelayError) else str(exc)
            if col is not None:
                col.record(
                    "create_and_dispatch_plan",
                    False,
                    {"target_agent": target, "error": msg, "status": status},
                )
            return {"ok": False, "status": status, "error": msg}

    def convene_roundtable(
        topic: str,
        participants: list[str],
        scope: str = "demo",
        mode: str = "autonomous",
    ) -> dict[str, Any]:
        """Convene a multi-agent roundtable on RelayDesk with Saber serving as Facilitator."""
        eff_scope = str(scope or config.default_scope).strip() or config.default_scope
        clean_parts = [
            str(p).strip()
            for p in (participants or [])
            if str(p).strip() and str(p).strip() != config.actor
        ]
        col = _collector()
        if not clean_parts:
            return {"ok": False, "error": "至少需要指定一位非 Saber 的圆桌参会 Agent"}
        try:
            rt = relay.create_roundtable(
                topic=topic,
                participants=clean_parts,
                scope=eff_scope,
                mode=mode,
            )
            rt_id = str(rt.get("id") or "")
            if col is not None:
                if rt_id:
                    col.roundtable_id = rt_id
                col.record(
                    "convene_roundtable",
                    True,
                    {"roundtable_id": rt_id, "participants": clean_parts, "mode": mode},
                )
            return {
                "ok": True,
                "roundtable_id": rt_id,
                "topic": rt.get("topic", topic),
                "participants": clean_parts,
                "status": rt.get("status", "open"),
            }
        except RelayError as exc:
            if col is not None:
                col.record("convene_roundtable", False, {"error": exc.message, "status": exc.status})
            return {"ok": False, "status": exc.status, "error": exc.message}

    def issue_arbitration_ruling(
        roundtable_id: str,
        ruling_text: str,
        next_speaker: str = "",
    ) -> dict[str, Any]:
        """Record Saber's formal arbitration ruling (stance='arbitration') on an active roundtable."""
        col = _collector()
        rt_id = str(roundtable_id or "").strip()
        if not rt_id:
            return {"ok": False, "error": "roundtable_id 不能为空"}
        try:
            res = relay.issue_arbitration(
                rt_id,
                ruling_text=ruling_text,
                next_speaker=next_speaker,
            )
            if col is not None:
                col.roundtable_id = rt_id
                col.ruling = str(ruling_text).strip()[:2000]
                col.record(
                    "issue_arbitration_ruling",
                    True,
                    {"roundtable_id": rt_id, "stance": "arbitration", "next_speaker": next_speaker},
                )
            return {
                "ok": True,
                "roundtable_id": rt_id,
                "stance": "arbitration",
                "status": res.get("status", "open"),
            }
        except (RelayError, ValueError) as exc:
            status = exc.status if isinstance(exc, RelayError) else 400
            msg = exc.message if isinstance(exc, RelayError) else str(exc)
            if col is not None:
                col.record(
                    "issue_arbitration_ruling",
                    False,
                    {"roundtable_id": rt_id, "error": msg, "status": status},
                )
            return {"ok": False, "status": status, "error": msg}

    def verify_and_accept_task(
        task_id: str,
        verdict: str = "verified",
        note: str = "",
    ) -> dict[str, Any]:
        """Execute Saber's third-party verification and acceptance (POST /api/tasks/<id>/accept)."""
        col = _collector()
        tid = str(task_id or "").strip()
        clean_verdict = "disputed" if str(verdict).strip().lower() == "disputed" else "verified"
        if not tid:
            return {"ok": False, "error": "task_id 不能为空"}
        try:
            res = relay.accept_task(tid, verdict=clean_verdict, note=note)
            if col is not None:
                if tid not in col.task_ids:
                    col.task_ids.append(tid)
                col.record(
                    "verify_and_accept_task",
                    True,
                    {"task_id": tid, "verdict": clean_verdict, "note": note[:200]},
                )
            return {
                "ok": True,
                "task_id": tid,
                "verdict": clean_verdict,
                "result": res,
            }
        except (RelayError, ValueError) as exc:
            status = exc.status if isinstance(exc, RelayError) else 400
            msg = exc.message if isinstance(exc, RelayError) else str(exc)
            if col is not None:
                col.record(
                    "verify_and_accept_task",
                    False,
                    {"task_id": tid, "verdict": clean_verdict, "error": msg, "status": status},
                )
            return {"ok": False, "status": status, "error": msg}

    def remember_fact(
        content: str,
        category: str = "experience",
        subject_key: str = "",
        supersedes_memory_id: str = "",
        importance: float | None = None,
        memory_tier: str = "",
    ) -> dict[str, Any]:
        """Persist a long-term personal memory entry into AvalonSqliteMemoryService with optional supersede."""
        col = _collector()
        source_run_id = col.run_id if col is not None else ""
        try:
            entry = memory_service.remember(
                content,
                category=category,
                memory_tier=memory_tier or None,
                importance=importance,
                subject_key=subject_key,
                supersedes_memory_id=supersedes_memory_id,
                app_name=config.app_name,
                user_id="owner",
                source_run_id=source_run_id,
                metadata={"author": config.actor},
            )
            if col is not None:
                col.remembered_explicitly = True
                col.record(
                    "remember_fact",
                    True,
                    {"memory_id": entry["id"], "category": entry["category"], "memory_tier": entry.get("memory_tier", "")},
                )
            return {"ok": True, "memory": entry}
        except (ValueError, sqlite3.Error) as exc:
            return {"ok": False, "error": str(exc)}

    def recall_memories(query: str) -> dict[str, Any]:
        """Search Saber's persistent SQLite long-term memory for owner preferences, project notes, and rulings."""
        col = _collector()
        try:
            items = memory_service.list_memories(
                app_name=config.app_name,
                user_id="owner",
                query=query,
                limit=8,
            )
        except sqlite3.Error as exc:
            if col is not None:
                col.record("recall_memories", False, {"query": str(query)[:120], "error": type(exc).__name__})
            return {"ok": False, "query": query, "memories": [], "count": 0, "error": str(exc)}
        compact = [
            {
                "id": item["id"],
                "category": item["category"],
                "content": item["content"],
                "created_at": item["created_at"],
            }
            for item in items
        ]
        if col is not None:
            col.record("recall_memories", True, {"query": str(query)[:120], "hits": len(compact)})
        return {"ok": True, "query": query, "memories": compact, "count": len(compact)}

    def request_human_gate(reason: str, proposed_action: str) -> dict[str, Any]:
        """Pause the current coordination run in awaiting_human_gate for constitutional owner redlines without executing."""
        col = _collector()
        clean_reason = str(reason or "触发机主宪章红线").strip()[:1000]
        clean_action = str(proposed_action or "").strip()[:1000]
        if col is not None:
            col.human_gate_requested = True
            col.human_gate_reason = clean_reason
            col.record(
                "request_human_gate",
                True,
                {"reason": clean_reason, "proposed_action": clean_action},
            )
            if col.run_id:
                try:
                    run_store.update_run(
                        col.run_id,
                        status="awaiting_human_gate",
                        summary=f"等待机主审批：{clean_reason}",
                        actions=col.actions,
                    )
                except KeyError:
                    pass
        return {
            "ok": True,
            "status": "awaiting_human_gate",
            "executed": False,
            "reason": clean_reason,
            "proposed_action": clean_action,
            "human_redlines": list(config.charter.human_redlines),
        }

    def delegate_to_peer_saber(
        node_id: str,
        prompt: str,
        scope: str = "demo",
        direct_url: str = "",
    ) -> dict[str, Any]:
        """Delegate a coordination prompt to a peer Saber node via direct Tailscale A2A JSON-RPC or Hub proxy."""
        col = _collector()
        clean_node = str(node_id or "").strip().lower()
        clean_prompt = str(prompt or "").strip()
        eff_scope = str(scope or config.default_scope).strip() or config.default_scope
        if not clean_node or not clean_prompt:
            return {"ok": False, "error": "node_id 和 prompt 均不能为空"}

        # Optional direct A2A v1.0 JSON-RPC invocation (strictly allowlisted configured peers only).
        target_direct = str(direct_url or "").strip()
        if target_direct:
            import ssl
            from urllib.parse import urlsplit

            parsed_direct = urlsplit(target_direct)
            if (
                parsed_direct.scheme not in {"http", "https"}
                or not parsed_direct.hostname
                or parsed_direct.username
                or parsed_direct.password
                or parsed_direct.query
                or parsed_direct.fragment
            ):
                if col is not None:
                    col.record("delegate_to_peer_saber", False, {"node_id": clean_node, "mode": "direct-a2a", "error": "invalid_url"})
                return {"ok": False, "node_id": clean_node, "mode": "direct-a2a", "error": "无效的直连 A2A URL"}

            host_lower = parsed_direct.hostname.lower()
            configured_origins = {
                (urlsplit(u).scheme, (urlsplit(u).hostname or "").lower(), urlsplit(u).port)
                for u in config.remote_a2a_urls
            }
            is_configured = (parsed_direct.scheme, host_lower, parsed_direct.port) in configured_origins
            if not is_configured:
                if col is not None:
                    col.record("delegate_to_peer_saber", False, {"node_id": clean_node, "mode": "direct-a2a", "error": "ssrf_blocked"})
                return {
                    "ok": False,
                    "node_id": clean_node,
                    "mode": "direct-a2a",
                    "error": "拒绝向未在 remote_a2a_urls 白名单登记的地址直连发送 A2A 凭据",
                }

            exec_ctx = ACTIVE_EXECUTION_CONTEXT.get()
            hop_meta = exec_ctx.next_federation_metadata() if exec_ctx is not None else {}
            rpc_body = {
                "jsonrpc": "2.0",
                "id": f"saber-a2a-{uuid.uuid4().hex[:10]}",
                "method": "message/send",
                "params": {
                    "message": {
                        "messageId": f"msg-{uuid.uuid4().hex[:12]}",
                        "role": "user",
                        "parts": [{"kind": "text", "text": clean_prompt}],
                    },
                    "metadata": {
                        "scope": eff_scope,
                        **hop_meta,
                    },
                },
            }
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if hop_meta:
                headers["X-Avalon-Hop-Count"] = str(hop_meta.get("hop_count", 1))
                headers["X-Avalon-Trust-Tier"] = str(hop_meta.get("caller_tier", "owner_self"))
                if hop_meta.get("caller_node_id"):
                    headers["X-Avalon-Caller-Node"] = str(hop_meta["caller_node_id"])
                if hop_meta.get("visited_nodes"):
                    headers["X-Avalon-Visited-Nodes"] = ",".join(hop_meta["visited_nodes"])
            token = config.read_remote_a2a_token()
            if token:
                headers["Authorization"] = f"Bearer {token}"
            handlers: list[Any] = [ProxyHandler({}), _NoRedirect()]
            if config.remote_a2a_ca_file and config.remote_a2a_ca_file.is_file():
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.load_verify_locations(cafile=str(config.remote_a2a_ca_file))
                from urllib.request import HTTPSHandler
                handlers.append(HTTPSHandler(context=ctx))
            opener = build_opener(*handlers)
            req = Request(
                target_direct.rstrip("/") + "/",
                data=json.dumps(rpc_body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            direct_timeout = max(DEFAULT_PEER_WAIT_SECONDS, float(config.peer_command_timeout_s))
            try:
                with opener.open(req, timeout=direct_timeout) as resp:
                    raw_bytes = resp.read(MAX_A2A_RESPONSE_BYTES + 1)
                    if len(raw_bytes) > MAX_A2A_RESPONSE_BYTES:
                        raise ValueError("Direct A2A response exceeded size limit")
                    parsed = json.loads(raw_bytes.decode("utf-8"))
                if col is not None:
                    col.record("delegate_to_peer_saber", True, {"node_id": clean_node, "mode": "direct-a2a"})
                return {"ok": True, "node_id": clean_node, "mode": "direct-a2a", "result": parsed}
            except Exception as exc:
                if col is not None:
                    col.record("delegate_to_peer_saber", False, {"node_id": clean_node, "mode": "direct-a2a", "error": type(exc).__name__})
                return {"ok": False, "node_id": clean_node, "mode": "direct-a2a", "error": f"Direct A2A failed: {type(exc).__name__}"}

        # Hub-proxied outbound federation path (aligned >= 65s with remote execution timeout).
        peer_wait = max(DEFAULT_PEER_WAIT_SECONDS, float(config.peer_command_timeout_s))
        exec_ctx = ACTIVE_EXECUTION_CONTEXT.get()
        hop_meta = exec_ctx.next_federation_metadata() if exec_ctx is not None else {}
        try:
            res = relay.delegate_node_command(
                clean_node,
                prompt=clean_prompt,
                scope=eff_scope,
                wait_seconds=peer_wait,
                hop_count=hop_meta.get("hop_count") if hop_meta else None,
                visited_nodes=hop_meta.get("visited_nodes") if hop_meta else None,
                caller_tier=str(hop_meta.get("caller_tier") or ""),
            )
            remote_status = str(res.get("status") or "").strip().lower()
            remote_ok = bool(res.get("ok", True)) and remote_status not in {
                "failed",
                "rejected",
                "policy_denied",
                "error",
            }
            if col is not None:
                col.record(
                    "delegate_to_peer_saber",
                    remote_ok,
                    {
                        "node_id": clean_node,
                        "mode": res.get("routed", "hub-proxy"),
                        "envelope_id": res.get("envelope_id", ""),
                        "status": res.get("status", ""),
                    },
                )
            return {**res, "ok": remote_ok, "node_id": clean_node, "mode": res.get("routed", "hub-proxy")}
        except (RelayError, ValueError) as exc:
            status = exc.status if isinstance(exc, RelayError) else 400
            msg = exc.message if isinstance(exc, RelayError) else str(exc)
            if col is not None:
                col.record("delegate_to_peer_saber", False, {"node_id": clean_node, "error": msg, "status": status})
            return {"ok": False, "node_id": clean_node, "status": status, "error": msg}

    def list_available_skills() -> dict[str, Any]:
        """List read-only open SKILL.md entries discovered in this workspace and state directory."""
        col = _collector()
        skills = resolved_skills.list_skills()
        if col is not None:
            col.record("list_available_skills", True, {"count": len(skills)})
        return {"ok": True, "skills": skills, "count": len(skills)}

    def load_skill_guide(name: str) -> dict[str, Any]:
        """Lazy-load the full markdown guide for one named SKILL.md entry (read-only, path & manifest verified)."""
        col = _collector()
        exec_ctx = ACTIVE_EXECUTION_CONTEXT.get()
        caller_tier = exec_ctx.caller_tier if exec_ctx is not None else "owner_self"
        try:
            loaded = resolved_skills.load_skill(name, caller_tier=caller_tier)
        except (ValueError, KeyError, OSError) as exc:
            if col is not None:
                col.record("load_skill_guide", False, {"name": str(name)[:80], "error": str(exc)})
            return {"ok": False, "error": str(exc)}
        # Enforce Skill Manifest allowed-tools intersection rule on the active run context.
        if exec_ctx is not None and isinstance(loaded.get("manifest"), dict):
            m = loaded["manifest"]
            exec_ctx.activate_skill(
                SkillManifest(
                    name=str(m.get("name") or loaded["name"]),
                    description=str(m.get("description") or ""),
                    source=str(m.get("source") or loaded.get("source") or "repo"),
                    slug=str(m.get("slug") or loaded.get("slug") or ""),
                    sha256=str(m.get("sha256") or loaded.get("sha256") or ""),
                    allowed_tools=tuple(m.get("allowed_tools") or ()),
                    risk_level=str(m.get("risk_level") or "readonly"),
                    trust_tiers=tuple(m.get("trust_tiers") or ()),
                    max_steps=m.get("max_steps"),
                    tags=tuple(m.get("tags") or ()),
                    export_a2a=bool(m.get("export_a2a", False)),
                    version=str(m.get("version") or ""),
                )
            )
        if col is not None:
            col.record("load_skill_guide", True, {"name": loaded["name"], "chars": loaded["chars"], "sha256": loaded.get("sha256", "")[:12]})
        return {"ok": True, **loaded}

    def read_core_memory(block: str = "") -> dict[str, Any]:
        """Read Saber's persistent editable Core Memory blocks (all blocks or one named block)."""
        col = _collector()
        if resolved_core_memory is None:
            return {"ok": False, "error": "CoreMemoryStore 未初始化"}
        clean_block = str(block or "").strip()
        try:
            if clean_block:
                item = resolved_core_memory.get_block(clean_block)
                if col is not None:
                    col.record("read_core_memory", True, {"block": clean_block})
                return {
                    "ok": True,
                    "block": item,
                    "fts5_enabled": resolved_core_memory.fts5_enabled,
                }
            blocks = resolved_core_memory.get_blocks()
            if col is not None:
                col.record("read_core_memory", True, {"block_count": len(blocks)})
            return {
                "ok": True,
                "blocks": blocks,
                "fts5_enabled": resolved_core_memory.fts5_enabled,
            }
        except (ValueError, sqlite3.Error) as exc:
            return {"ok": False, "error": str(exc)}

    def update_core_memory_block(block: str, content: str) -> dict[str, Any]:
        """Update a safe non-redline Core Memory block (owner_profile, active_focus, or node_identity)."""
        col = _collector()
        if resolved_core_memory is None:
            return {"ok": False, "error": "CoreMemoryStore 未初始化"}
        clean_block = str(block or "").strip()
        if clean_block == "charter_notes":
            msg = "charter_notes 属于宪章红线记忆块，Agent 工具不得擅自改写，须由机主显式修改"
            if col is not None:
                col.record("update_core_memory_block", False, {"block": clean_block, "error": msg})
            return {"ok": False, "error": msg}
        try:
            updated = resolved_core_memory.update_block(
                clean_block,
                content,
                updated_by=config.actor,
            )
        except (ValueError, sqlite3.Error) as exc:
            if col is not None:
                col.record("update_core_memory_block", False, {"block": clean_block, "error": str(exc)})
            return {"ok": False, "error": str(exc)}
        if col is not None:
            col.record("update_core_memory_block", True, {"block": clean_block, "chars": updated["chars"]})
        return {"ok": True, "block": updated}

    def get_heartbeat_status() -> dict[str, Any]:
        """Inspect Saber's read-only charter-gated Heartbeat status, latest alerts, and tick history."""
        col = _collector()
        if heartbeat_engine is None:
            state = {
                "enabled": False,
                "interval_seconds": config.heartbeat_interval_seconds,
                "last_tick_at": "",
                "last_status": "disabled",
                "last_alerts": [],
                "history": [],
            }
        else:
            state = heartbeat_engine.get_state(history_limit=8)
        if col is not None:
            col.record(
                "get_heartbeat_status",
                True,
                {"enabled": state["enabled"], "last_status": state["last_status"]},
            )
        return {"ok": True, **state}

    return [
        inspect_roster_and_threads,
        create_and_dispatch_plan,
        convene_roundtable,
        issue_arbitration_ruling,
        verify_and_accept_task,
        delegate_to_peer_saber,
        remember_fact,
        recall_memories,
        list_available_skills,
        load_skill_guide,
        read_core_memory,
        update_core_memory_block,
        get_heartbeat_status,
        request_human_gate,
    ]
