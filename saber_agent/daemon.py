"""Loopback Native-Lite HTTP daemon (:8779) and Relay SSE Reactor for Saber.

Zero ``google.adk`` / ``starlette`` / ``uvicorn`` dependencies.
Exposes full Saber REST API, A2A JSON-RPC 2.0, persistent Work Ledger & Reflection endpoints,
strict SEC-P0-05 / NEW-P0-05 security guards, and evidence-gated SSE task & handoff processing.
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import os
import re
import secrets
import socket
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from desk.net_bind import ExclusiveTCPServerMixin, is_supervised_process, service_port_lock
from desk.runtime import OwnerBusy

from .agent import SaberControlError, SaberRuntime, build_a2a_agent_card
from .config import LOOPBACK_HOSTS, SaberConfig
from .guardrails import ExecutionContext, normalize_trust_tier
from .runtime_protocol import SABER_VERSION
from .tools import RelayError

logger = logging.getLogger("saber_agent.daemon")

HAS_ASGI_STACK: bool = False
MAX_REQUEST_BODY = 256 * 1024  # 256 KiB


def _has_explicit_verification_evidence(data: Mapping[str, Any]) -> tuple[bool, str]:
    """Return ``(verified, evidence_reason)`` ONLY when explicit machine proof or human confirmation exists."""
    if not isinstance(data, Mapping):
        return False, "missing_payload"
    if data.get("human_confirmed") is True:
        return True, "human_confirmed"
    confirmed_by = str(data.get("confirmed_by") or data.get("approved_by") or "").strip().lower()
    if confirmed_by in {"owner", "human", "local_owner"} and data.get("human_confirmed") is not False:
        return True, f"human_confirmed:{confirmed_by}"

    for key in ("verification", "verification_evidence", "checks"):
        ev = data.get(key)
        if not isinstance(ev, Mapping):
            continue
        if ev.get("passed") is not True:
            continue
        raw_failed = ev.get("failed_count", 0)
        try:
            if int(raw_failed or 0) > 0:
                continue
        except (TypeError, ValueError):
            continue
        has_concrete_proof = (
            ev.get("exit_code") == 0
            or bool(ev.get("tests_passed"))
            or bool(ev.get("checks_passed"))
            or bool(ev.get("artifact_verified"))
            or bool(str(ev.get("sha256") or "").strip())
            or bool(str(ev.get("report_path") or "").strip())
        )
        if has_concrete_proof:
            kind = str(ev.get("kind") or key).strip() or "machine_check"
            return True, f"machine_verified:{kind}"
    return False, "missing_verification_evidence"


class RelaySseReactor:
    """Background daemon subscribing to RelayDesk `/api/events/stream` with exponential backoff."""

    def __init__(
        self,
        runtime: SaberRuntime,
        *,
        initial_backoff: float = 1.0,
        max_backoff: float = 30.0,
    ) -> None:
        self.runtime = runtime
        self.initial_backoff = max(0.1, float(initial_backoff))
        self.max_backoff = max(self.initial_backoff, float(max_backoff))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_stream: Any = None
        self._stream_lock = threading.Lock()
        self._reply_lock = threading.Lock()
        self._replied_messages: list[str] = []
        self._replied_set: set[str] = set()
        self._executor: ThreadPoolExecutor | None = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="saber-sse-worker"
        )
        self.last_event_id: int | None = None
        self.events_processed: int = 0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="saber-sse-worker"
            )
        self._thread = threading.Thread(
            target=self._run_loop,
            name="saber-sse-reactor",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        with self._stream_lock:
            stream = self._active_stream
            self._active_stream = None
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        executor = self._executor
        self._executor = None
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def _run_loop(self) -> None:
        backoff = self.initial_backoff
        while not self._stop_event.is_set():
            if not self.runtime.config.read_bearer_token():
                if self._stop_event.wait(backoff):
                    break
                backoff = min(self.max_backoff, backoff * 2.0)
                continue
            try:
                resp = self.runtime.relay_client.open_sse(
                    last_event_id=self.last_event_id,
                    topics=["message.created", "task.*", "roundtable.*", "handoff.*"],
                    timeout=35.0,
                )
                with self._stream_lock:
                    self._active_stream = resp
                backoff = self.initial_backoff
                self._consume_stream(resp)
            except Exception as exc:
                if not self._stop_event.is_set():
                    logger.debug("SSE reactor disconnected (%s); retrying in %.1fs", type(exc).__name__, backoff)
            finally:
                with self._stream_lock:
                    stream = self._active_stream
                    self._active_stream = None
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            if self._stop_event.wait(backoff):
                break
            backoff = min(self.max_backoff, backoff * 2.0)

    def _consume_stream(self, resp: Any) -> None:
        event_type = "message"
        event_id: int | None = None
        data_lines: list[str] = []

        while not self._stop_event.is_set():
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                if data_lines:
                    payload_raw = "\n".join(data_lines)
                    try:
                        payload = json.loads(payload_raw)
                    except ValueError:
                        payload = {"raw": payload_raw}
                    if not isinstance(payload, dict):
                        payload = {"value": payload}
                    if event_id is not None:
                        self.last_event_id = event_id
                    self.handle_event(event_type, payload)
                event_type = "message"
                event_id = None
                data_lines = []
                continue
            if line.startswith(":"):
                continue
            field_name, _, field_val = line.partition(":")
            val = field_val.lstrip(" ")
            if field_name == "event":
                event_type = val or "message"
            elif field_name == "id":
                try:
                    event_id = int(val)
                except ValueError:
                    pass
            elif field_name == "data":
                data_lines.append(val)

    def handle_event(self, event_type: str, data: dict[str, Any]) -> None:
        """Process one SSE event from RelayDesk without rubber-stamping task acceptance."""
        self.events_processed += 1
        self.runtime._touch_last_seen()
        if event_type in {"hello", "ping"}:
            return
        if self.runtime.is_paused() or self.runtime.is_revoked():
            return

        if event_type == "message.created":
            self._handle_message_created(data)
        elif event_type == "task.updated":
            self._handle_task_updated(data)
        elif event_type == "task.accepted":
            self._handle_task_terminal(data, new_status="completed")
        elif event_type == "task.disputed":
            self._handle_task_terminal(data, new_status="awaiting_human_gate")
        elif event_type.startswith("roundtable."):
            self._handle_roundtable_event(event_type, data)
        elif event_type.startswith("handoff."):
            self._handle_handoff_event(data)

    def _mark_message_seen(self, message_id: str) -> bool:
        with self._reply_lock:
            if message_id in self._replied_set:
                return False
            self._replied_set.add(message_id)
            self._replied_messages.append(message_id)
            if len(self._replied_messages) > 500:
                dropped = self._replied_messages.pop(0)
                self._replied_set.discard(dropped)
            return True

    def _fetch_me_safe(self) -> dict[str, Any] | None:
        try:
            me = self.runtime.relay_client.get_me()
            return me if isinstance(me, dict) else None
        except Exception as exc:
            logger.warning("Actor verification failed via /api/me (%s); denying trigger.", exc)
            return None

    def _is_owner_sender(self, sender_id: str, *, me: dict[str, Any] | None = None) -> bool:
        """Verify sender is the local human owner (blocks Confused Deputy @saber escalation)."""
        clean_sender = str(sender_id or "").strip()
        if not clean_sender or clean_sender == self.runtime.config.actor:
            return False
        me_doc = me if isinstance(me, dict) else self._fetch_me_safe()
        if not isinstance(me_doc, dict):
            return False

        raw_members = me_doc.get("members")
        members = raw_members if isinstance(raw_members, list) else []
        matched_member = next(
            (
                m
                for m in members
                if isinstance(m, dict) and str(m.get("id") or "").strip() == clean_sender
            ),
            None,
        )

        def _member_is_owner_human(member: dict[str, Any]) -> bool:
            role = str(member.get("role") or "").strip().lower()
            if role != "user":
                return False
            kind = str(member.get("member_kind") or "").strip().lower()
            if kind in {"collaborator", "byoa_agent", "host_agent", "agent"}:
                return False
            if (
                bool(member.get("collaborator"))
                or bool(member.get("is_collaborator"))
                or bool(member.get("archived"))
                or bool(member.get("principal_actor"))
            ):
                return False
            return True

        explicit_owner = str(me_doc.get("owner_id") or "").strip()
        if explicit_owner:
            if clean_sender != explicit_owner:
                return False
            if matched_member is not None:
                return _member_is_owner_human(matched_member)
            return True

        if matched_member is None:
            return False
        return _member_is_owner_human(matched_member)

    def _is_same_scope_agent(
        self,
        sender_id: str,
        *,
        scope: str,
        me: dict[str, Any] | None = None,
    ) -> bool:
        """Verify sender is an authenticated, non-collaborator, non-archived agent in the same scope."""
        clean_sender = str(sender_id or "").strip()
        if not clean_sender or clean_sender == self.runtime.config.actor:
            return False
        me_doc = me if isinstance(me, dict) else self._fetch_me_safe()
        if not isinstance(me_doc, dict):
            return False
        members = me_doc.get("members") if isinstance(me_doc.get("members"), list) else []
        matched = next(
            (
                m
                for m in members
                if isinstance(m, dict) and str(m.get("id") or "").strip() == clean_sender
            ),
            None,
        )
        if matched is None:
            return False
        if str(matched.get("role") or "").strip().lower() != "agent":
            return False
        kind = str(matched.get("member_kind") or "").strip().lower()
        if kind == "collaborator" or bool(matched.get("collaborator")) or bool(matched.get("is_collaborator")):
            return False
        if bool(matched.get("archived")):
            return False
        member_scopes = matched.get("scopes")
        if isinstance(member_scopes, (list, tuple)) and member_scopes:
            eff_scope = str(scope or self.runtime.config.default_scope).strip()
            if eff_scope not in {str(s).strip() for s in member_scopes}:
                return False
        return True

    def _handle_message_created(self, data: dict[str, Any]) -> None:
        thread_id = str(data.get("thread_id") or "").strip()
        message_id = str(data.get("message_id") or data.get("id") or "").strip()
        sender = str(data.get("actor") or "").strip()
        target = str(data.get("target") or "").strip()
        self_actor = self.runtime.config.actor
        if not thread_id or not message_id or not sender or sender == self_actor:
            return
        if target and target != self_actor:
            return
        if not self._mark_message_seen(message_id):
            return
        executor = self._executor
        if executor is not None:
            try:
                executor.submit(self._reply_to_chat_message, thread_id, message_id, sender, target)
                return
            except RuntimeError:
                pass
        threading.Thread(
            target=self._reply_to_chat_message,
            args=(thread_id, message_id, sender, target),
            name=f"saber-chat-{message_id[:8]}",
            daemon=True,
        ).start()

    def _reply_to_chat_message(
        self,
        thread_id: str,
        message_id: str,
        sender: str,
        target: str,
    ) -> None:
        """Process @saber messages: owner runs commands; same-scope agents may submit safe Tier-0 handoffs only."""
        self_actor = self.runtime.config.actor
        me_doc = self._fetch_me_safe()
        if me_doc is None:
            return
        sender_is_owner = self._is_owner_sender(sender, me=me_doc)

        try:
            detail = self.runtime.relay_client.get_thread(thread_id)
        except Exception as exc:
            logger.debug("Saber chat fetch failed for thread %s: %s", thread_id, exc)
            return
        messages = detail.get("messages") or []
        msg = next((m for m in messages if isinstance(m, dict) and m.get("id") == message_id), None)
        if not msg:
            return
        msg_kind = str(msg.get("kind") or "chat").strip().lower()
        if msg_kind not in {"chat", "handoff"}:
            return
        actual_sender = str(msg.get("actor") or "").strip()
        if not actual_sender or actual_sender != sender:
            logger.warning(
                "Blocked mismatched @saber message actor=%s (event sender=%s)",
                actual_sender,
                sender,
            )
            return
        text = str(msg.get("text") or "").strip()
        if not text:
            return
        msg_target = str(msg.get("target") or target or "").strip()
        addressed = msg_target == self_actor or bool(
            re.search(rf"(?:^|[\s，。！？,:：])@?{re.escape(self_actor)}(?:$|[\s，。！？,:：])", text, re.IGNORECASE)
        )
        if not addressed:
            return
        scope = str((detail.get("thread") or {}).get("scope") or self.runtime.config.default_scope)

        # Path A: Verified local human owner -> full Saber command execution (routed by SaberDispatchRouter).
        if sender_is_owner and self._is_owner_sender(actual_sender, me=me_doc):
            try:
                res = self.runtime.run_command(
                    prompt=text,
                    scope=scope,
                    user_id="owner",
                    session_id=f"thread-{thread_id[:24]}",
                )
                reply_text = str(res.get("reply") or "").strip()
                if not reply_text:
                    return
                self.runtime.relay_client.post_message(
                    thread_id,
                    reply_text,
                    target=actual_sender,
                    parent_id=message_id,
                    key=f"saber-reply-{message_id}",
                )
            except Exception as exc:
                logger.warning("Saber failed to reply to owner chat %s: %s", message_id, exc)
            return

        # Path B: Same-scope authenticated non-collaborator agent (e.g. `muse`) ->
        # STRICTLY allow safe structured handoff/forwarding via Tier-0 (0-token Vault + DispatchEnvelope + Ledger).
        # Any forged privilege escalation, control command, path traversal, or redline is HARD BLOCKED by guardrails!
        if not self._is_same_scope_agent(actual_sender, scope=scope, me=me_doc):
            logger.warning(
                "Blocked non-owner @saber chat trigger from actor=%s (Confused Deputy protection)",
                actual_sender,
            )
            return

        handoff_event = {
            "kind": "handoff" if msg_kind == "handoff" else "",
            "text": text,
            "content": text,
            "scope": scope,
            "thread_id": thread_id,
            "source_actor": actual_sender,
            "caller_actor": actual_sender,
            "caller_tier": "delegated_agent",
        }
        decision = self.runtime.router.classify(handoff_event)
        if decision.blocked or decision.tier != 0 or decision.route != "handoff_vault_envelope":
            logger.warning(
                "Blocked non-owner agent @saber trigger from actor=%s (route=%s, redline=%s)",
                actual_sender,
                decision.route,
                decision.redline,
            )
            try:
                self.runtime.audit_store.record(
                    tool_name="sse_agent_handoff_guard",
                    decision="human_gate" if decision.tier == 2 else "deny",
                    ok=False,
                    reason=decision.reason,
                    kwargs={"text": text[:240]},
                    ctx=ExecutionContext(
                        caller_tier="delegated_agent",
                        caller_actor=actual_sender,
                        caller_node_id="",
                        self_node_id=self.runtime.config.node_id,
                        run_id=f"sse_{message_id[:12]}",
                        session_id=f"thread-{thread_id[:24]}",
                    ),
                )
            except Exception:
                pass
            if decision.tier == 2:
                try:
                    self.runtime.ledger.record_work_item(
                        kind="escalation",
                        thread_id=thread_id,
                        source_actor=actual_sender,
                        target_actor="owner",
                        title=text[:120],
                        status="escalated",
                        delivery_state="escalated",
                        blocker_category=decision.redline or "redline",
                        llm_tier_used=2,
                        tokens_actual=0,
                        event_detail={"message_id": message_id, "blocked_by": "guardrails"},
                    )
                except Exception:
                    pass
            return

        # Legitimate structured handoff from same-scope authenticated agent -> Tier-0 0-token Vault + Envelope + Ledger!
        t0_res = self.runtime.router.execute_tier0_handoff(
            handoff_event,
            relay_client=self.runtime.relay_client,
            ledger=self.runtime.ledger,
            audit_store=self.runtime.audit_store,
        )
        if t0_res.get("ok") and t0_res.get("reply"):
            try:
                self.runtime.relay_client.post_message(
                    thread_id,
                    str(t0_res["reply"]),
                    target=str(t0_res.get("target_actor") or actual_sender),
                    parent_id=message_id,
                    key=f"saber-handoff-{message_id}",
                )
            except Exception as exc:
                logger.warning("Saber failed to post Tier-0 handoff receipt %s: %s", message_id, exc)

    def _handle_task_updated(self, data: dict[str, Any]) -> None:
        """Record task deliveries in ledger as ``pending_review``; NEVER rubber-stamp ``verdict='verified'``."""
        task_id = str(data.get("task_id") or data.get("id") or "").strip()
        status = str(data.get("status") or "").strip().lower()
        target_actor = str(data.get("actor") or data.get("target") or "").strip()
        acceptor_id = str(data.get("acceptor_id") or "").strip()
        thread_id = str(data.get("thread_id") or "").strip()
        if not task_id:
            return
        runs = self.runtime.run_store.find_runs_by_task(task_id)

        if status == "succeeded":
            has_evidence, evidence_reason = _has_explicit_verification_evidence(data)
            can_accept = (
                target_actor != self.runtime.config.actor
                and (not acceptor_id or acceptor_id == self.runtime.config.actor)
            )

            # ONLY accept when explicit machine verification evidence OR human confirmation is present.
            if has_evidence and can_accept:
                accepted_ok = False
                err_msg = ""
                try:
                    self.runtime.relay_client.accept_task(
                        task_id,
                        verdict="verified",
                        note=f"Saber 核验签收（证据：{evidence_reason}）。",
                    )
                    accepted_ok = True
                except RelayError as exc:
                    err_msg = exc.message

                for run in runs:
                    if run["status"] in {"completed", "revoked"}:
                        continue
                    if accepted_ok:
                        self.runtime.run_store.append_run_action(
                            run["id"],
                            {
                                "tool": "sse_evidence_verify",
                                "ok": True,
                                "task_id": task_id,
                                "verdict": "verified",
                                "evidence": evidence_reason,
                            },
                            status="completed",
                            summary=f"任务 {task_id} 已凭验证证据（{evidence_reason}）完成签收。",
                        )
                    else:
                        self.runtime.run_store.append_run_action(
                            run["id"],
                            {
                                "tool": "sse_evidence_verify",
                                "ok": False,
                                "task_id": task_id,
                                "error": err_msg,
                            },
                            status="verifying",
                        )
                try:
                    self.runtime.ledger.record_work_item(
                        kind="review",
                        thread_id=thread_id,
                        source_actor=target_actor,
                        target_actor=self.runtime.config.actor,
                        title=f"任务交付核验 {task_id}",
                        status="completed" if accepted_ok else "pending_review",
                        delivery_state="verified" if accepted_ok else "pending_review",
                        blocker_category="" if accepted_ok else "accept_api_error",
                        llm_tier_used=0,
                        tokens_actual=0,
                        event_detail={"task_id": task_id, "evidence": evidence_reason, "accepted": accepted_ok},
                    )
                except Exception:
                    pass
                return

            # Default path: NO blind rubber-stamp! Mark ledger `pending_review` and leave run in `verifying`.
            for run in runs:
                if run["status"] in {"completed", "revoked"}:
                    continue
                self.runtime.run_store.append_run_action(
                    run["id"],
                    {
                        "tool": "sse_delivery_pending_review",
                        "ok": True,
                        "task_id": task_id,
                        "delivery_state": "pending_review",
                        "reason": evidence_reason,
                    },
                    status="verifying",
                    summary=f"任务 {task_id} 已交付，已登记账本待核验（delivery_state=pending_review），未自动签收。",
                )
            try:
                self.runtime.ledger.record_work_item(
                    kind="review",
                    thread_id=thread_id,
                    source_actor=target_actor,
                    target_actor=self.runtime.config.actor,
                    title=f"待核验交付 {task_id}",
                    status="pending_review",
                    delivery_state="pending_review",
                    blocker_category="missing_evidence",
                    llm_tier_used=0,
                    tokens_actual=0,
                    event_detail={"task_id": task_id, "reason": evidence_reason, "rubber_stamp_blocked": True},
                )
            except Exception:
                pass
        elif status in {"failed", "cancelled", "rejected"}:
            for run in runs:
                if run["status"] not in {"completed", "revoked"}:
                    self.runtime.run_store.update_run(
                        run["id"],
                        status="failed",
                        summary=f"关联任务 {task_id} 结束于状态 {status}。",
                    )
            try:
                self.runtime.ledger.record_work_item(
                    kind="task",
                    thread_id=thread_id,
                    source_actor=target_actor,
                    target_actor=self.runtime.config.actor,
                    title=f"任务失败 {task_id}",
                    status="blocked",
                    delivery_state="failed",
                    blocker_category=status,
                    llm_tier_used=0,
                    tokens_actual=0,
                    event_detail={"task_id": task_id, "status": status},
                )
            except Exception:
                pass

    def _handle_task_terminal(self, data: dict[str, Any], *, new_status: str) -> None:
        task_id = str(data.get("task_id") or data.get("id") or "").strip()
        if not task_id:
            return
        for run in self.runtime.run_store.find_runs_by_task(task_id):
            if run["status"] not in {"revoked"}:
                self.runtime.run_store.update_run(run["id"], status=new_status)
        if new_status == "awaiting_human_gate":
            try:
                self.runtime.ledger.record_work_item(
                    kind="review",
                    thread_id=str(data.get("thread_id") or ""),
                    source_actor=str(data.get("actor") or ""),
                    target_actor="owner",
                    title=f"争议任务 {task_id}",
                    status="escalated",
                    delivery_state="disputed",
                    blocker_category="disputed_delivery",
                    llm_tier_used=0,
                    tokens_actual=0,
                    event_detail={"task_id": task_id},
                )
            except Exception:
                pass

    def _handle_roundtable_event(self, event_type: str, data: dict[str, Any]) -> None:
        rt_id = str(data.get("roundtable_id") or data.get("id") or "").strip()
        if not rt_id:
            return
        rt_status = str(data.get("status") or "").strip().lower()
        for run in self.runtime.run_store.find_runs_by_roundtable(rt_id):
            if run["status"] == "revoked":
                continue
            next_status = run["status"]
            if rt_status in {"converged", "closed"}:
                next_status = "completed"
            elif event_type == "roundtable.turn" and data.get("stance") == "arbitration":
                next_status = "arbitrated"
            self.runtime.run_store.update_run(run["id"], status=next_status)

    def _handle_handoff_event(self, data: dict[str, Any]) -> None:
        handoff_id = str(data.get("handoff_id") or data.get("id") or "").strip()
        thread_id = str(data.get("thread_id") or "").strip()
        if not handoff_id or not thread_id:
            return
        for run in self.runtime.run_store.list_runs(limit=30):
            if run["thread_id"] == thread_id and handoff_id not in run["handoff_ids"]:
                self.runtime.run_store.update_run(
                    run["id"],
                    handoff_ids=[*run["handoff_ids"], handoff_id],
                )


_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _parse_json_float_strict(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"non-finite JSON float: {value}")
    return parsed


def _parse_json_bytes_strict(raw: bytes) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
    if len(raw) > MAX_REQUEST_BODY:
        return None, (413, {"error": "Request body exceeds limit"})
    if not raw:
        return {}, None
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_json_constant,
            parse_float=_parse_json_float_strict,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, (400, {"error": "Request body must be valid UTF-8 JSON"})
    if not isinstance(parsed, dict):
        return None, (400, {"error": "Request JSON must be an object"})
    return parsed, None


def _build_health_payload(runtime: SaberRuntime, *, authenticated: bool = False) -> dict[str, Any]:
    """Return minimal unauth health (SEC-P0-05) or full status-aligned health when Bearer-authenticated."""
    if not authenticated:
        return {
            "ok": True,
            "engine": "native-lite",
            "version": SABER_VERSION,
            "ready": True,
        }
    return {
        "ok": True,
        "running": True,
        "engine": "native-lite",
        "runtime_mode": runtime.runtime_mode,
        "framework": "native-lite",
        "version": SABER_VERSION,
        "ready": True,
        "actor": runtime.config.actor,
        "node_id": runtime.config.node_id,
        "node_name": runtime.config.node_name,
        "a2a_enabled": True,
        "a2a_mounted": True,
        "paused": runtime.is_paused(),
        "revoked": runtime.is_revoked(),
    }


def _header_get(headers: Mapping[str, str] | Any, name: str) -> str:
    if headers is None:
        return ""
    val = headers.get(name)
    if val is not None:
        return str(val).strip()
    lower = name.lower()
    val_low = headers.get(lower)
    if val_low is not None:
        return str(val_low).strip()
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == lower:
                return str(v).strip()
    return ""


def _is_loopback_host_header(host_header: str) -> bool:
    raw = str(host_header or "").strip().lower()
    if not raw:
        return False
    if any(ch in raw for ch in ("/", "\\", "@", " ", "\t", "\r", "\n", "?", "#")):
        return False
    if raw.startswith("["):
        end = raw.find("]")
        if end <= 1:
            return False
        host = raw[1:end]
        rest = raw[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return False
            port = int(rest[1:])
            if not (1 <= port <= 65535):
                return False
        return host == "::1"
    host, sep, port_str = raw.partition(":")
    if sep:
        if not port_str.isdigit():
            return False
        port = int(port_str)
        if not (1 <= port <= 65535):
            return False
    return host in {"127.0.0.1", "localhost"}


AUTH_MAX_FAILURES: int = 10
AUTH_FAIL_WINDOW_SECONDS: float = 60.0
UNAUTH_PROBE_MAX_FAILURES: int = 60

_TRUST_TIER_RANK: dict[str, int] = {
    "untrusted_chat": 0,
    "external_peer": 1,
    "delegated_agent": 2,
    "owner_self": 3,
}


def _min_trust_tier(a: str, b: str) -> str:
    na = normalize_trust_tier(a)
    nb = normalize_trust_tier(b)
    return na if _TRUST_TIER_RANK.get(na, 0) <= _TRUST_TIER_RANK.get(nb, 0) else nb


class DaemonAuthRateLimiter:
    """Per-source-IP sliding-window authentication failure rate limiter for Saber :8779."""

    def __init__(
        self,
        *,
        max_failures: int = AUTH_MAX_FAILURES,
        window_seconds: float = AUTH_FAIL_WINDOW_SECONDS,
        max_unauth_probes: int = UNAUTH_PROBE_MAX_FAILURES,
    ) -> None:
        self.max_failures = max(1, int(max_failures))
        self.window_seconds = max(1.0, float(window_seconds))
        self.max_unauth_probes = max(self.max_failures, int(max_unauth_probes))
        self._lock = threading.Lock()
        self._cred_failures: dict[str, deque[float]] = {}
        self._probe_failures: dict[str, deque[float]] = {}

    def _prune_locked(self, store: dict[str, deque[float]], key: str, cutoff: float) -> deque[float] | None:
        bucket = store.get(key)
        if not bucket:
            return None
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            store.pop(key, None)
            return None
        return bucket

    def check(self, client_ip: str) -> tuple[bool, int]:
        key = str(client_ip or "unknown").strip() or "unknown"
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            cred_b = self._prune_locked(self._cred_failures, key, cutoff)
            if cred_b is not None and len(cred_b) >= self.max_failures:
                retry_after = max(1, int(math.ceil(cred_b[0] + self.window_seconds - now)))
                return False, retry_after
            probe_b = self._prune_locked(self._probe_failures, key, cutoff)
            if probe_b is not None and len(probe_b) >= self.max_unauth_probes:
                retry_after = max(1, int(math.ceil(probe_b[0] + self.window_seconds - now)))
                return False, retry_after
            return True, 0

    def record_failure(self, client_ip: str, *, had_credential: bool) -> tuple[bool, int]:
        key = str(client_ip or "unknown").strip() or "unknown"
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            store = self._cred_failures if had_credential else self._probe_failures
            limit = self.max_failures if had_credential else self.max_unauth_probes
            if len(store) > 1024:
                store.clear()
            bucket = store.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            bucket.append(now)
            if len(bucket) >= limit:
                retry_after = max(1, int(math.ceil(bucket[0] + self.window_seconds - now)))
                return True, retry_after
            return False, 0

    def clear(self, client_ip: str) -> None:
        key = str(client_ip or "unknown").strip() or "unknown"
        with self._lock:
            self._cred_failures.pop(key, None)
            self._probe_failures.pop(key, None)


def _extract_caller_context(
    headers: Mapping[str, str] | Any,
    body: Mapping[str, Any] | None = None,
    *,
    origin_transport: str = "local",
    self_node_id: str = "",
    preserve_missing_as_none: bool = False,
) -> dict[str, Any]:
    """Extract verified caller trust tier and cross-node federation hop lineage (Fail-Closed NEW-P0-04)."""
    body_map = body if isinstance(body, Mapping) else {}
    norm_self = str(self_node_id or "").strip().lower()

    hdr_tier = _header_get(headers, "X-Avalon-Trust-Tier")
    body_tier = str(body_map.get("caller_tier") or "").strip()

    hdr_actor = _header_get(headers, "X-Avalon-Caller-Actor")
    body_actor = str(body_map.get("caller_actor") or body_map.get("from_actor") or "").strip()

    hdr_node = _header_get(headers, "X-Avalon-Caller-Node").strip().lower()
    body_node = str(body_map.get("caller_node_id") or body_map.get("from_node") or "").strip().lower()
    caller_node_id = hdr_node or body_node

    hdr_hop = _header_get(headers, "X-Avalon-Hop-Count")
    has_body_hop = body_map.get("hop_count") is not None and str(body_map.get("hop_count")).strip() != ""
    has_hop = bool(hdr_hop) or has_body_hop
    raw_hop = hdr_hop or (str(body_map.get("hop_count")) if has_body_hop else "")
    hop_count: int | None
    if has_hop:
        try:
            hop_count = max(0, int(raw_hop))
        except ValueError:
            hop_count = 0
    else:
        hop_count = None if preserve_missing_as_none else 0

    visited_raw = _header_get(headers, "X-Avalon-Visited-Nodes")
    body_visited = body_map.get("visited_nodes")
    has_visited = bool(visited_raw) or isinstance(body_visited, (list, tuple))
    visited_list: list[str] = []
    if visited_raw:
        for p in visited_raw.split(","):
            clean = p.strip().lower()
            if clean and clean not in visited_list:
                visited_list.append(clean)
    if isinstance(body_visited, (list, tuple)):
        for item in body_visited:
            s = str(item or "").strip().lower()
            if s and s not in visited_list:
                visited_list.append(s)
    visited_nodes: tuple[str, ...] | None = (
        tuple(visited_list) if has_visited else (None if preserve_missing_as_none else ())
    )

    is_cross_node = (
        origin_transport == "federation"
        or bool(caller_node_id and caller_node_id != norm_self)
        or bool(hop_count and hop_count > 0)
        or bool(visited_list)
    )

    caller_tier: str | None
    if hdr_tier:
        caller_tier = normalize_trust_tier(hdr_tier)
        if body_tier:
            caller_tier = _min_trust_tier(caller_tier, normalize_trust_tier(body_tier))
    elif is_cross_node:
        caller_tier = "external_peer"
        if body_tier:
            caller_tier = _min_trust_tier("external_peer", normalize_trust_tier(body_tier))
    elif body_tier:
        caller_tier = normalize_trust_tier(body_tier)
    else:
        caller_tier = None if preserve_missing_as_none else "owner_self"

    caller_actor: str | None = hdr_actor or body_actor or (None if preserve_missing_as_none else "owner")

    return {
        "caller_tier": caller_tier,
        "caller_actor": caller_actor,
        "caller_node_id": caller_node_id if (caller_node_id or not preserve_missing_as_none) else None,
        "origin_transport": origin_transport,
        "hop_count": hop_count,
        "visited_nodes": visited_nodes,
        "tier_verified_by_header": bool(hdr_tier),
    }


def _extract_bearer_token(auth_header: str) -> str:
    raw = str(auth_header or "").strip()
    if len(raw) > 7 and raw[:7].lower() == "bearer ":
        return raw[7:].strip()
    return ""


def _is_token_valid(headers: Mapping[str, str] | Any, valid_tokens: tuple[str, ...]) -> bool:
    provided = _extract_bearer_token(_header_get(headers, "Authorization"))
    if not provided or not valid_tokens:
        return False
    for expected in valid_tokens:
        if expected and hmac.compare_digest(provided, expected):
            return True
    return False


def _validate_daemon_request(
    method: str,
    path: str,
    headers: Mapping[str, str] | Any,
    valid_tokens: tuple[str, ...],
    *,
    client_ip: str = "127.0.0.1",
    rate_limiter: DaemonAuthRateLimiter | None = None,
) -> tuple[int, dict[str, Any], dict[str, str]] | None:
    """Enforce SEC-P0-05 + NEW-P0-05 loopback Host, Origin/Sec-Fetch-Site CSRF, rate-limited Bearer auth, JSON CT."""
    upper_method = str(method or "GET").strip().upper()
    norm_path = str(path or "/").rstrip("/") or "/"
    is_a2a = upper_method == "POST" and norm_path == "/"

    host_val = _header_get(headers, "Host")
    if not _is_loopback_host_header(host_val):
        return 421, {"error": "Forbidden non-loopback Host header"}, {}

    origin_val = _header_get(headers, "Origin")
    if origin_val:
        return 403, {"error": "Cross-origin / browser Origin requests are forbidden on Saber daemon"}, {}
    sec_fetch_site = _header_get(headers, "Sec-Fetch-Site").lower()
    if sec_fetch_site and sec_fetch_site != "none":
        return 403, {"error": f"Forbidden Sec-Fetch-Site header: {sec_fetch_site}"}, {}

    if upper_method == "GET" and norm_path in {"/health", "/v1/saber/health"}:
        return None

    if rate_limiter is not None:
        rl_ok, retry_after = rate_limiter.check(client_ip)
        if not rl_ok:
            rl_hdrs = {"Retry-After": str(retry_after)}
            if is_a2a:
                return (
                    429,
                    {
                        "jsonrpc": "2.0",
                        "error": {
                            "code": -32029,
                            "message": f"Too Many Requests: authentication rate limit exceeded (retry after {retry_after}s)",
                        },
                    },
                    rl_hdrs,
                )
            return (
                429,
                {"error": f"Too Many Requests: authentication rate limit exceeded (retry after {retry_after}s)"},
                rl_hdrs,
            )

    auth_raw = _header_get(headers, "Authorization")
    if not _is_token_valid(headers, valid_tokens):
        if rate_limiter is not None:
            rate_limiter.record_failure(client_ip, had_credential=bool(auth_raw))
        extra_hdrs = {"WWW-Authenticate": "Bearer"}
        if is_a2a:
            return (
                401,
                {"jsonrpc": "2.0", "error": {"code": -32001, "message": "Unauthorized A2A caller"}},
                extra_hdrs,
            )
        return 401, {"error": "Unauthorized: valid Bearer token required"}, extra_hdrs

    if rate_limiter is not None:
        rate_limiter.clear(client_ip)

    require_json_ct = upper_method in {"POST", "PUT", "PATCH"}
    if upper_method == "DELETE":
        raw_cl = _header_get(headers, "Content-Length")
        has_te = bool(_header_get(headers, "Transfer-Encoding"))
        has_body = has_te or (raw_cl.isdigit() and int(raw_cl) > 0)
        require_json_ct = has_body
    if require_json_ct:
        ct_raw = _header_get(headers, "Content-Type")
        media_type = ct_raw.split(";", 1)[0].strip().lower() if ct_raw else ""
        if media_type != "application/json":
            return (
                415,
                {"error": "Unsupported Media Type: Content-Type must be application/json"},
                {},
            )

    return None


def _create_daemon_token_resolver(
    runtime: SaberRuntime,
    *,
    auth_token: str | None = None,
) -> tuple[Callable[[], tuple[str, ...]], str]:
    """Create a privilege-separated token resolver that ALWAYS provisions dedicated `.relay/tokens/saber`."""
    explicit = str(auth_token or "").strip()
    ephemeral = ""
    if not explicit:
        saber_tok = runtime.config.read_bearer_token()
        if not saber_tok:
            created = runtime.config.ensure_daemon_token()
            if not created and not runtime.config.read_daemon_tokens():
                ephemeral = secrets.token_urlsafe(32)

    def _resolve() -> tuple[str, ...]:
        tokens: list[str] = []
        if explicit:
            tokens.append(explicit)
        for tok in runtime.config.read_daemon_tokens():
            if tok and tok not in tokens:
                tokens.append(tok)
        if ephemeral and ephemeral not in tokens:
            tokens.append(ephemeral)
        return tuple(tokens)

    primary = explicit or (_resolve()[0] if _resolve() else "")
    return _resolve, primary


def _format_sessions_payload(sessions_resp: Any) -> dict[str, Any]:
    items = []
    for sess in getattr(sessions_resp, "sessions", None) or []:
        items.append(
            {
                "id": str(getattr(sess, "id", "")),
                "app_name": str(getattr(sess, "app_name", "")),
                "user_id": str(getattr(sess, "user_id", "")),
                "last_update_time": float(getattr(sess, "last_update_time", 0.0) or 0.0),
                "state": dict(getattr(sess, "state", {}) or {}),
            }
        )
    return {"ok": True, "sessions": items, "count": len(items), "running": True}


def _build_heartbeat_payload(state: dict[str, Any], *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": True,
        "enabled": bool(state["enabled"]),
        "interval_seconds": int(state["interval_seconds"]),
        "last_tick_at": str(state["last_tick_at"]),
        "last_status": str(state["last_status"]),
        "last_summary": str(state.get("last_summary", "")),
        "last_alerts": list(state["last_alerts"]),
        "overdue_items": list(state.get("overdue_items", [])),
        "blocked_items": list(state.get("blocked_items", [])),
        "history": list(state["history"]),
        "running": True,
    }
    if extra:
        payload.update(extra)
    return payload


def _dispatch_memory_post_sync(
    runtime: SaberRuntime, body: dict[str, Any], *, default_add: bool = False
) -> tuple[int, dict[str, Any]]:
    action = str(body.get("action") or "").strip().lower()
    if not action and default_add and "content" in body:
        action = "add"
    if action == "add":
        content = str(body.get("content") or "").strip()
        category = str(body.get("category") or "preference").strip() or "preference"
        if not content:
            return 400, {"error": "记忆内容 content 不能为空"}
        raw_imp = body.get("importance")
        parsed_imp: float | None = None
        if raw_imp is not None and not isinstance(raw_imp, bool):
            try:
                parsed_imp = float(raw_imp)
            except (TypeError, ValueError):
                return 400, {"error": "importance 须为浮点数"}
        entry = runtime.memory_service.remember(
            content,
            category=category,
            memory_tier=str(body.get("memory_tier") or body.get("tier") or "").strip() or None,
            importance=parsed_imp,
            pinned=bool(body.get("pinned", False)),
            subject_key=str(body.get("subject_key") or "").strip(),
            supersedes_memory_id=str(body.get("supersedes_memory_id") or "").strip(),
            app_name=runtime.config.app_name,
            user_id="owner",
            metadata={"author": "owner"},
        )
        total = runtime.memory_service.count_memories(
            app_name=runtime.config.app_name,
            user_id="owner",
        )
        return 200, {"ok": True, "memory": entry, "total": total}
    if action == "delete":
        memory_id = str(body.get("id") or body.get("memory_id") or "").strip()
        if not memory_id:
            return 400, {"error": "缺少待删除记忆 id"}
        deleted = runtime.memory_service.delete_memory_sync(
            memory_id,
            app_name=runtime.config.app_name,
            user_id="owner",
        )
        total = runtime.memory_service.count_memories(
            app_name=runtime.config.app_name,
            user_id="owner",
        )
        return 200, {"ok": True, "deleted": deleted, "total": total}
    if action == "clear":
        cleared = runtime.memory_service.clear_memories(
            app_name=runtime.config.app_name,
            user_id="owner",
        )
        return 200, {"ok": True, "cleared": cleared, "total": 0}
    return 400, {"error": "memory action 须为 add、delete 或 clear"}


def _dispatch_heartbeat_post_sync(runtime: SaberRuntime, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    action = str(body.get("action") or "").strip().lower()
    if action not in {"toggle", "run_now", "configure"}:
        return 400, {"ok": False, "error": "heartbeat action 须为 toggle、run_now 或 configure"}
    if action == "run_now":
        tick = runtime.heartbeat_engine.run_tick_now(trigger="manual")
        state = runtime.heartbeat_engine.get_state(history_limit=12)
        return 200, _build_heartbeat_payload(state, extra={"action": "run_now", "tick": tick})

    raw_interval = body.get("interval_seconds")
    parsed_interval: int | None = None
    if raw_interval is not None:
        if isinstance(raw_interval, bool) or (
            isinstance(raw_interval, float) and not math.isfinite(raw_interval)
        ):
            return 400, {"ok": False, "error": "interval_seconds 须为正整数"}
        try:
            parsed_interval = int(raw_interval)
        except (TypeError, ValueError, OverflowError):
            return 400, {"ok": False, "error": "interval_seconds 须为正整数"}
        if parsed_interval <= 0:
            return 400, {"ok": False, "error": "interval_seconds 必须大于 0"}

    if action == "toggle":
        if "enabled" in body and body["enabled"] is not None:
            target_enabled = bool(body["enabled"])
        else:
            cur = runtime.heartbeat_engine.get_state(history_limit=1)
            target_enabled = not bool(cur["enabled"])
        try:
            state = runtime.heartbeat_engine.configure(
                enabled=target_enabled,
                interval_seconds=parsed_interval,
            )
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        return 200, _build_heartbeat_payload(state, extra={"action": "toggle"})

    target_enabled_opt = bool(body["enabled"]) if "enabled" in body and body["enabled"] is not None else None
    try:
        state = runtime.heartbeat_engine.configure(
            enabled=target_enabled_opt,
            interval_seconds=parsed_interval,
        )
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    return 200, _build_heartbeat_payload(state, extra={"action": "configure"})


def _dispatch_core_memory_post_sync(runtime: SaberRuntime, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    action = str(body.get("action") or "").strip().lower()
    if action == "compact":
        raw_keep = body.get("max_keep", 200)
        if isinstance(raw_keep, bool) or (
            isinstance(raw_keep, float) and not math.isfinite(raw_keep)
        ):
            return 400, {"ok": False, "error": "max_keep 须为正整数"}
        try:
            max_keep = int(raw_keep)
        except (TypeError, ValueError, OverflowError):
            return 400, {"ok": False, "error": "max_keep 须为正整数"}
        if max_keep <= 0:
            return 400, {"ok": False, "error": "max_keep 须为正整数"}
        compacted = runtime.memory_service.compact_old_memories(
            max_keep=max_keep,
            app_name=runtime.config.app_name,
            user_id="owner",
        )
        blocks = runtime.core_memory.get_blocks()
        return 200, {
            "ok": True,
            "action": "compact",
            "compaction": compacted,
            "blocks": blocks,
            "fts5_enabled": bool(runtime.core_memory.fts5_enabled),
            "running": True,
        }

    block_key = str(body.get("block") or body.get("key") or "").strip()
    content = body.get("content")
    if not block_key or not isinstance(content, str):
        return 400, {"ok": False, "error": "缺少有效的 block 或 content 字段"}
    try:
        updated = runtime.core_memory.update_block(
            block_key,
            content,
            updated_by="owner",
        )
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    runtime.refresh_instruction()
    blocks = runtime.core_memory.get_blocks()
    return 200, {
        "ok": True,
        "updated": updated,
        "blocks": blocks,
        "fts5_enabled": bool(runtime.core_memory.fts5_enabled),
        "running": True,
    }


def _dispatch_control_sync(runtime: SaberRuntime, action: str) -> tuple[int, dict[str, Any]]:
    try:
        res = runtime.apply_control(action)
    except ValueError as exc:
        return 400, {"error": str(exc)}
    res["status"] = runtime.status_snapshot()
    return 200, res


def _match_reflection_approve_id(path: str) -> str:
    for prefix in ("/api/saber/reflections/", "/v1/saber/reflections/", "/reflections/"):
        if path.startswith(prefix) and path.endswith("/approve"):
            mid = path[len(prefix) : -len("/approve")].strip("/")
            if mid and "/" not in mid:
                return unquote(mid).strip()
    return ""


def build_daemon_asgi_app(*args: Any, **kwargs: Any) -> Any:
    """Backward-compatible stub: Starlette/Uvicorn ASGI dual-stack removed in lean native-lite mode."""
    del args, kwargs
    raise RuntimeError("starlette/uvicorn ASGI mode removed; use SaberDaemonServer native-lite mode.")


def _make_native_lite_handler(
    runtime: SaberRuntime,
    *,
    token_resolver: Callable[[], tuple[str, ...]] | None = None,
    auth_token: str | None = None,
    rate_limiter: DaemonAuthRateLimiter | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Create pure-stdlib HTTP handler implementing 100% of Saber REST, Ledger, Reflections & A2A endpoints."""
    resolve_tokens = token_resolver or _create_daemon_token_resolver(runtime, auth_token=auth_token)[0]
    limiter = rate_limiter or DaemonAuthRateLimiter()

    class _NativeLiteSaberHandler(BaseHTTPRequestHandler):
        server_version = f"AvalonSaberLite/{SABER_VERSION}"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            logger.debug("saber-lite: " + format, *args)

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            *,
            extra_headers: Mapping[str, str] | None = None,
        ) -> None:
            raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            try:
                self.send_response(int(status))
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                for hk, hv in _SECURITY_HEADERS.items():
                    self.send_header(hk, hv)
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(raw)
            except (ConnectionError, TimeoutError, OSError):
                pass

        def _read_json(self) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len:
                return {}, None
            try:
                length = int(raw_len)
            except ValueError:
                return None, (400, {"error": "Invalid Content-Length header"})
            if length < 0 or length > MAX_REQUEST_BODY:
                return None, (413, {"error": "Request body exceeds limit"})
            raw = self.rfile.read(length) if length > 0 else b""
            return _parse_json_bytes_strict(raw)

        def _dispatch(self, method: str) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query, keep_blank_values=False)

            client_ip = str(self.client_address[0]) if self.client_address else "127.0.0.1"
            valid_tokens = resolve_tokens()
            err_result = _validate_daemon_request(
                method,
                path,
                self.headers,
                valid_tokens,
                client_ip=client_ip,
                rate_limiter=limiter,
            )
            if err_result is not None:
                raw_cl = (self.headers.get("Content-Length") or "").strip()
                if raw_cl.isdigit():
                    cl = int(raw_cl)
                    if 0 < cl <= 8192:
                        try:
                            self.rfile.read(cl)
                        except OSError:
                            pass
                st, err_payload, extra_hdrs = err_result
                return self._send_json(st, err_payload, extra_headers=extra_hdrs)

            def qget(key: str, default: str = "") -> str:
                vals = qs.get(key)
                return str(vals[0]) if vals else default

            if method == "GET":
                if path in {"/health", "/v1/saber/health"}:
                    is_auth = _is_token_valid(self.headers, valid_tokens)
                    return self._send_json(200, _build_health_payload(runtime, authenticated=is_auth))
                if path == "/api/saber/health":
                    return self._send_json(200, _build_health_payload(runtime, authenticated=True))
                if path in {"/status", "/v1/saber/status", "/api/saber/status"}:
                    probe = qget("probe", "0").strip().lower() in {"1", "true", "yes"}
                    return self._send_json(200, runtime.status_snapshot(probe_gateway=probe))
                if path in {"/.well-known/agent.json", "/.well-known/agent-card.json"}:
                    return self._send_json(200, runtime.get_a2a_card_dict())
                if path in {"/ledger", "/v1/saber/ledger", "/api/saber/ledger"}:
                    try:
                        limit = max(1, min(int(qget("limit", "50")), 500))
                    except ValueError:
                        limit = 50
                    items = runtime.ledger.list_work_items(
                        status=qget("status", ""),
                        delivery_state=qget("delivery_state", ""),
                        kind=qget("kind", ""),
                        thread_id=qget("thread_id", ""),
                        target_actor=qget("target_actor", ""),
                        source_actor=qget("source_actor", ""),
                        limit=limit,
                    )
                    metrics = runtime.ledger.summarize_metrics()
                    return self._send_json(
                        200,
                        {"ok": True, "items": items, "count": len(items), "metrics": metrics, "running": True},
                    )
                if path in {"/reflections", "/v1/saber/reflections", "/api/saber/reflections"}:
                    try:
                        limit = max(1, min(int(qget("limit", "20")), 200))
                    except ValueError:
                        limit = 20
                    raw_app = qget("approved", "").strip().lower()
                    approved_filter: bool | None = None
                    if raw_app in {"1", "true", "yes"}:
                        approved_filter = True
                    elif raw_app in {"0", "false", "no"}:
                        approved_filter = False
                    refs = runtime.ledger.list_reflections(approved=approved_filter, limit=limit)
                    return self._send_json(
                        200,
                        {"ok": True, "reflections": refs, "count": len(refs), "running": True},
                    )
                if path in {"/runs", "/v1/saber/runs"}:
                    try:
                        limit = max(1, min(int(qget("limit", "20")), 200))
                    except ValueError:
                        limit = 20
                    runs = runtime.run_store.list_runs(limit=limit)
                    status_filter = qget("status", "").strip().lower()
                    if status_filter:
                        runs = [r for r in runs if str(r.get("status") or "").lower() == status_filter]
                    return self._send_json(200, {"runs": runs, "running": True})
                if path in {"/sessions", "/v1/saber/sessions"}:
                    sessions_resp = asyncio.run(
                        runtime.session_service.list_sessions(
                            app_name=runtime.config.app_name,
                            user_id="owner",
                        )
                    )
                    return self._send_json(200, _format_sessions_payload(sessions_resp))
                if path in {"/audit", "/v1/saber/audit"}:
                    try:
                        limit = max(1, min(int(qget("limit", "50")), 500))
                    except ValueError:
                        limit = 50
                    entries = runtime.audit_store.list_entries(
                        run_id=qget("run_id", ""),
                        decision=qget("decision", ""),
                        tool_name=qget("tool_name", ""),
                        caller_tier=qget("caller_tier", ""),
                        limit=limit,
                    )
                    chain = runtime.audit_store.verify_chain()
                    return self._send_json(
                        200,
                        {"ok": True, "entries": entries, "count": len(entries), "chain": chain, "running": True},
                    )
                if path in {"/memory", "/v1/saber/memories"}:
                    try:
                        limit = max(1, min(int(qget("limit", "40")), 200))
                    except ValueError:
                        limit = 40
                    tier = qget("tier", "") or qget("memory_tier", "")
                    include_sup = qget("include_superseded", "0").strip().lower() in {"1", "true", "yes"}
                    record_acc = qget("record_access", "0").strip().lower() in {"1", "true", "yes"}
                    items = runtime.memory_service.list_memories(
                        app_name=runtime.config.app_name,
                        user_id="owner",
                        query=qget("q", ""),
                        category=qget("category", ""),
                        memory_tier=tier,
                        include_superseded=include_sup,
                        record_access=record_acc,
                        limit=limit,
                    )
                    total = runtime.memory_service.count_memories(
                        app_name=runtime.config.app_name,
                        user_id="owner",
                        include_superseded=include_sup,
                    )
                    return self._send_json(200, {"memories": items, "total": total, "running": True})
                if path in {"/skills", "/v1/saber/skills"}:
                    req_name = qget("name", "").strip()
                    if req_name:
                        try:
                            loaded = runtime.skills_registry.load_skill(req_name)
                        except ValueError as exc:
                            return self._send_json(400, {"ok": False, "error": str(exc)})
                        except KeyError as exc:
                            return self._send_json(404, {"ok": False, "error": str(exc)})
                        return self._send_json(200, {"ok": True, "skill": loaded, "running": True})
                    skills = runtime.skills_registry.list_skills()
                    return self._send_json(200, {"ok": True, "skills": skills, "count": len(skills), "running": True})
                if path in {"/heartbeat", "/v1/saber/heartbeat"}:
                    try:
                        limit = max(1, min(int(qget("limit", "12")), 100))
                    except ValueError:
                        limit = 12
                    state = runtime.heartbeat_engine.get_state(history_limit=limit)
                    return self._send_json(200, _build_heartbeat_payload(state))
                if path in {"/core-memory", "/v1/saber/core-memory"}:
                    blocks = runtime.core_memory.get_blocks()
                    return self._send_json(
                        200,
                        {
                            "ok": True,
                            "blocks": blocks,
                            "fts5_enabled": bool(runtime.core_memory.fts5_enabled),
                            "running": True,
                        },
                    )
                return self._send_json(404, {"error": "Not Found"})

            if method == "DELETE":
                mem_id = ""
                if path.startswith("/v1/saber/memories/"):
                    mem_id = unquote(path[len("/v1/saber/memories/") :]).strip()
                elif path.startswith("/memory/"):
                    mem_id = unquote(path[len("/memory/") :]).strip()
                elif path in {"/v1/saber/memories", "/memory"}:
                    mem_id = qget("id", "").strip()
                    if not mem_id:
                        body, err = self._read_json()
                        if err is not None:
                            return self._send_json(err[0], err[1])
                        mem_id = str((body or {}).get("id") or (body or {}).get("memory_id") or "").strip()
                else:
                    return self._send_json(404, {"error": "Not Found"})
                if not mem_id:
                    return self._send_json(400, {"error": "缺少待删除记忆 id"})
                deleted = runtime.memory_service.delete_memory_sync(
                    mem_id,
                    app_name=runtime.config.app_name,
                    user_id="owner",
                )
                total = runtime.memory_service.count_memories(
                    app_name=runtime.config.app_name,
                    user_id="owner",
                )
                return self._send_json(200, {"ok": True, "deleted": deleted, "total": total})

            if method == "PUT":
                if path in {"/core-memory", "/v1/saber/core-memory"}:
                    body, err = self._read_json()
                    if err is not None:
                        return self._send_json(err[0], err[1])
                    assert body is not None
                    st, payload = _dispatch_core_memory_post_sync(runtime, body)
                    return self._send_json(st, payload)
                return self._send_json(404, {"error": "Not Found"})

            if method == "POST":
                if path == "/":
                    if runtime.is_revoked():
                        return self._send_json(
                            403,
                            {"jsonrpc": "2.0", "error": {"code": -32003, "message": "Saber 统筹授权已被机主撤回（revoked）"}},
                        )
                    if runtime.is_paused():
                        return self._send_json(
                            403,
                            {"jsonrpc": "2.0", "error": {"code": -32003, "message": "Saber 当前处于暂停状态（paused）"}},
                        )
                    body, err = self._read_json()
                    if err is not None:
                        return self._send_json(err[0], err[1])
                    assert body is not None
                    caller_ctx = _extract_caller_context(
                        self.headers,
                        origin_transport="a2a",
                        self_node_id=runtime.config.node_id,
                        preserve_missing_as_none=True,
                    )
                    st, payload = runtime.handle_a2a_jsonrpc(body, caller_context=caller_ctx)
                    return self._send_json(st, payload)

                if path == "/v1/saber/pause":
                    st, payload = _dispatch_control_sync(runtime, "pause")
                    return self._send_json(st, payload)
                if path == "/v1/saber/resume":
                    st, payload = _dispatch_control_sync(runtime, "resume")
                    return self._send_json(st, payload)
                if path == "/v1/saber/heartbeat/trigger":
                    st, payload = _dispatch_heartbeat_post_sync(runtime, {"action": "run_now"})
                    return self._send_json(st, payload)

                body, err = self._read_json()
                if err is not None:
                    return self._send_json(err[0], err[1])
                assert body is not None

                approve_ref_id = _match_reflection_approve_id(path)
                if approve_ref_id:
                    caller_ctx = _extract_caller_context(
                        self.headers,
                        body,
                        origin_transport="local",
                        self_node_id=runtime.config.node_id,
                    )
                    approver = str(body.get("approved_by") or caller_ctx.get("caller_actor") or "owner").strip()
                    caller_tier = str(caller_ctx.get("caller_tier") or "untrusted_chat")
                    try:
                        res = runtime.ledger.approve_reflection(
                            approve_ref_id,
                            approved_by=approver,
                            caller_tier=caller_tier,
                        )
                        return self._send_json(200, res)
                    except PermissionError as exc:
                        return self._send_json(403, {"ok": False, "error": str(exc)})
                    except KeyError as exc:
                        return self._send_json(404, {"ok": False, "error": str(exc)})
                    except ValueError as exc:
                        return self._send_json(400, {"ok": False, "error": str(exc)})

                if path in {"/memory", "/v1/saber/memories"}:
                    st, payload = _dispatch_memory_post_sync(
                        runtime, body, default_add=(path == "/v1/saber/memories")
                    )
                    return self._send_json(st, payload)
                if path in {"/command", "/v1/saber/command", "/api/saber/command"}:
                    prompt = str(body.get("prompt") or "").strip()
                    scope = str(body.get("scope") or runtime.config.default_scope).strip() or runtime.config.default_scope
                    session_id = str(body.get("session_id") or "").strip() or None
                    if not prompt:
                        return self._send_json(400, {"error": "prompt 不能为空"})
                    caller_ctx = _extract_caller_context(
                        self.headers,
                        body,
                        origin_transport="local",
                        self_node_id=runtime.config.node_id,
                    )
                    caller_ctx.pop("tier_verified_by_header", None)
                    try:
                        result = runtime.execute_command(
                            prompt,
                            scope=scope,
                            user_id="owner",
                            session_id=session_id,
                            event_kind=str(body.get("kind") or ""),
                            thread_id=str(body.get("thread_id") or ""),
                            target_actor=str(body.get("target_actor") or ""),
                            project_alias=str(body.get("project_alias") or body.get("project") or ""),
                            **caller_ctx,
                        )
                    except SaberControlError as exc:
                        return self._send_json(exc.status, {"error": exc.message})
                    return self._send_json(200, result)
                if path in {"/control", "/v1/saber/control"}:
                    action = str(body.get("action") or "").strip().lower()
                    st, payload = _dispatch_control_sync(runtime, action)
                    return self._send_json(st, payload)
                if path in {"/heartbeat", "/v1/saber/heartbeat"}:
                    st, payload = _dispatch_heartbeat_post_sync(runtime, body)
                    return self._send_json(st, payload)
                if path in {"/core-memory", "/v1/saber/core-memory"}:
                    st, payload = _dispatch_core_memory_post_sync(runtime, body)
                    return self._send_json(st, payload)
                return self._send_json(404, {"error": "Not Found"})

            return self._send_json(405, {"error": f"Method {method} Not Allowed"})

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_PATCH(self) -> None:  # noqa: N802
            self._dispatch("PATCH")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._dispatch("OPTIONS")

    return _NativeLiteSaberHandler


class _NativeLiteHTTPServer(ExclusiveTCPServerMixin, ThreadingHTTPServer):
    """Pure-stdlib loopback ThreadingHTTPServer for Saber Native-Lite mode."""

    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler]) -> None:
        self.address_family = socket.AF_INET6 if ":" in server_address[0] else socket.AF_INET
        super().__init__(server_address, handler_cls)


class SaberDaemonServer:
    """Loopback-only HTTP daemon hosting pure-stdlib Native-Lite Saber (:8779)."""

    def __init__(
        self,
        runtime: SaberRuntime,
        *,
        enable_sse: bool | None = None,
        enable_heartbeat: bool | None = None,
        force_native_lite: bool = True,
        auth_token: str | None = None,
        acquire_port_lock: bool | None = None,
    ) -> None:
        del force_native_lite
        host = runtime.config.host
        if host not in LOOPBACK_HOSTS:
            raise ValueError(f"SaberDaemonServer refuses non-loopback bind: {host!r}")
        self.runtime = runtime
        self._use_asgi = False
        self.runtime_mode = "native-lite"
        self._port_lock_stack: ExitStack | None = None
        self._http_server: _NativeLiteHTTPServer | None = None
        self.sse_reactor: RelaySseReactor | None = None
        self.heartbeat_engine = None
        self._thread: threading.Thread | None = None
        self._serving = False

        requested_port = int(runtime.config.port)
        should_lock = (
            (requested_port > 0 and not is_supervised_process())
            if acquire_port_lock is None
            else bool(acquire_port_lock and requested_port > 0)
        )
        if should_lock:
            stack = ExitStack()
            try:
                stack.enter_context(
                    service_port_lock(getattr(runtime.config, "state_dir", None), "saber", requested_port)
                )
            except BaseException:
                stack.close()
                raise
            self._port_lock_stack = stack

        try:
            self._token_resolver, self._primary_token = _create_daemon_token_resolver(
                runtime, auth_token=auth_token
            )
            self.rate_limiter = DaemonAuthRateLimiter()
            self._ready_event = threading.Event()
            self._sock: socket.socket | None = None
            self.app: Any = None

            handler_cls = _make_native_lite_handler(
                runtime,
                token_resolver=self._token_resolver,
                rate_limiter=self.rate_limiter,
            )
            http_srv = _NativeLiteHTTPServer((host, requested_port), handler_cls)
            self._http_server = http_srv
            bound = http_srv.server_address
            self.server_address = (str(bound[0]), int(bound[1]))
            bound_port = int(bound[1])
            if bound_port != runtime.config.port:
                runtime.config.port = bound_port
            runtime.a2a_card = build_a2a_agent_card(
                runtime.config,
                force_native_lite=True,
                skills_registry=runtime.skills_registry,
                supported_tools=runtime.list_tools(),
            )
            runtime._a2a_app = None

            sse_enabled = runtime.config.enable_sse if enable_sse is None else bool(enable_sse)
            self.sse_reactor = RelaySseReactor(runtime) if sse_enabled else None
            hb_enabled = runtime.config.enable_heartbeat if enable_heartbeat is None else bool(enable_heartbeat)
            self._start_heartbeat = hb_enabled
            self.heartbeat_engine = runtime.heartbeat_engine
        except BaseException:
            if self._http_server is not None:
                try:
                    self._http_server.server_close()
                except Exception:
                    pass
                self._http_server = None
            self._release_port_lock()
            raise

    def _release_port_lock(self) -> None:
        stack = getattr(self, "_port_lock_stack", None)
        self._port_lock_stack = None
        if stack is not None:
            try:
                stack.close()
            except Exception:
                pass

    def __del__(self) -> None:
        self._release_port_lock()

    def get_auth_token(self) -> str:
        tokens = self._token_resolver()
        return tokens[0] if tokens else self._primary_token

    def __repr__(self) -> str:
        return f"<SaberDaemonServer mode={self.runtime_mode!r} url={self.base_url!r}>"

    @property
    def base_url(self) -> str:
        host = self.server_address[0]
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.server_address[1]}"

    def _run_native_http(self) -> None:
        assert self._http_server is not None
        self._serving = True
        self._ready_event.set()
        try:
            self._http_server.serve_forever(poll_interval=0.1)
        finally:
            self._serving = False
            self._ready_event.set()

    def start_background(self) -> threading.Thread:
        if self.sse_reactor is not None:
            self.sse_reactor.start()
        if self._start_heartbeat and self.heartbeat_engine is not None:
            self.heartbeat_engine.start()
        thread = threading.Thread(
            target=self._run_native_http,
            name="saber-native-lite-daemon",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        self._ready_event.wait(timeout=10.0)
        return thread

    def serve_until_stopped(self) -> None:
        if self.sse_reactor is not None:
            self.sse_reactor.start()
        if self._start_heartbeat and self.heartbeat_engine is not None:
            self.heartbeat_engine.start()
        try:
            self._run_native_http()
        finally:
            self.close_cleanly()

    def close_cleanly(self) -> None:
        try:
            if self.heartbeat_engine is not None:
                self.heartbeat_engine.stop()
            if self.sse_reactor is not None:
                self.sse_reactor.stop()
            if self._http_server is not None:
                if self._serving:
                    try:
                        self._http_server.shutdown()
                    except Exception:
                        pass
                try:
                    self._http_server.server_close()
                except Exception:
                    pass
            if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
                self._thread.join(timeout=6.0)
        finally:
            self._release_port_lock()


def create_daemon(
    config: SaberConfig,
    *,
    runtime: SaberRuntime | None = None,
    enable_sse: bool | None = None,
    enable_heartbeat: bool | None = None,
    force_native_lite: bool = True,
    auth_token: str | None = None,
    acquire_port_lock: bool | None = None,
) -> SaberDaemonServer:
    rt = runtime or SaberRuntime(config, force_native_lite=True)
    return SaberDaemonServer(
        rt,
        enable_sse=enable_sse,
        enable_heartbeat=enable_heartbeat,
        force_native_lite=force_native_lite,
        auth_token=auth_token,
        acquire_port_lock=acquire_port_lock,
    )


def main(argv: list[str] | None = None) -> int:
    """Standalone CLI entrypoint delegating to `saber_agent.__main__.main` with clean OwnerBusy handling."""
    from .__main__ import main as cli_main

    try:
        return cli_main(argv)
    except OwnerBusy as exc:
        print(f"Saber 启动失败：{exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
