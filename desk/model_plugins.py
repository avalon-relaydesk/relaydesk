"""Pluggable middleware engine for the Avalon / RelayDesk local model gateway.

Supports built-in plugins (model_rewrite, usage_metrics, rate_limit, privacy_guard,
header_inject, audit_log, agent_budget) plus explicitly allowlisted local Python plugin modules.
Hooks: before_route, on_select_upstream, before_upstream, on_stream_event,
after_response, on_usage, on_error.
"""
from collections import deque
import codecs
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import fnmatch
import importlib.util
import json
import os
from pathlib import Path
import re
import threading
import time

from .fs_compat import ensure_private_dir, ensure_private_file_permissions
from .privacy_engine import (
    PLACEHOLDER_RE,
    PrivacyBackendError,
    PrivacyBlockedError,
    PrivacyEngine,
    find_partial_placeholder_tail,
)
from .privacy_models import create_pii_backend


# Compliance guardrail: forbid injecting credential, transport, or client-fingerprint spoofing headers.
FORBIDDEN_INJECT_HEADERS = frozenset({
    "authorization",
    "x-api-key",
    "x-goog-api-key",
    "host",
    "content-length",
    "transfer-encoding",
    "cookie",
    "user-agent",
    "origin",
    "referer",
    "x-forwarded-for",
    "forwarded",
    "cf-connecting-ip",
    "x-real-ip",
    "x-avalon-probe",
    "x-app",
    "anthropic-beta",
})

# Backward-compatible export matching all semantic placeholders (`{{SECRET_...}}`, `{{PII_*_...}}`).
MASK_TOKEN_RE = PLACEHOLDER_RE

# Security guardrail: never allow untrusted config dicts to launch arbitrary binaries/commands.
_FORBIDDEN_PRIVACY_COMMAND_KEYS = frozenset({
    "worker_command",
    "python_executable",
    "pf_serve_bin",
    "pf_serve_model",
    "binary_path",
    "model_path",
    "extra_args",
    "command",
    "cmd",
})
_PRIVACY_PATH_OVERRIDE_KEYS = frozenset({
    "seed_path",
    "state_dir",
    "model_dir",
})
_SAFE_PRIVACY_L2_OPTION_KEYS = frozenset({
    "l2_model_id",
    "model_id",
    "ollama_url",
    "base_url",
    "ollama_model",
    "model",
    "threshold",
    "idle_timeout_s",
    "l2_timeout_s",
    "timeout_s",
})


# Use a single class identity for host plugins and standalone SDK plugins.
# The SDK itself never imports desk.
from .plugin_contract import GatewayPlugin, PluginContext, PluginError
from .model_usage import clamp_reported_usage, estimate_cost_usd, estimate_partial_stream_cost_usd
from .public_text import PRIVATE_MATERIAL


MAX_SSE_LINE_BYTES = 256 * 1024

_TOOL_CALL_FIELD_KEYS = frozenset({
    "tool_calls",
    "function_call",
    "tool_use",
    "functionCall",
    "arguments",
    "input",
    "partial_json",
})
_TOOL_CALL_OBJECT_TYPES = frozenset({
    "tool_use",
    "function_call",
    "input_json_delta",
    "response.function_call_arguments.delta",
    "response.function_call_arguments.done",
})
_RAW_TOOL_CALL_HINT_RE = re.compile(
    r'"(?:tool_calls|function_call|tool_use|functionCall|arguments|input_json_delta|partial_json|response\.function_call_arguments)"'
)


class ModelRewritePlugin(GatewayPlugin):
    """Rewrite incoming client model names (exact or glob) to configured gateway aliases."""

    name = "model_rewrite"

    def __init__(self, options):
        rules = options.get("rules", [])
        if not isinstance(rules, list) or not rules:
            raise ValueError("model_rewrite plugin requires a non-empty rules list")
        self.rules = []
        for rule in rules:
            if not isinstance(rule, dict) or set(rule) != {"match", "to"}:
                raise ValueError("each model_rewrite rule requires match and to")
            if not isinstance(rule["match"], str) or not isinstance(rule["to"], str) or not rule["match"] or not rule["to"]:
                raise ValueError("model_rewrite match and to must be non-empty strings")
            self.rules.append((rule["match"], rule["to"]))

    def before_route(self, ctx, payload):
        model = payload.get("model")
        if not isinstance(model, str):
            return payload
        for pattern, target in self.rules:
            if fnmatch.fnmatchcase(model, pattern):
                ctx.metadata["rewritten_from"] = model
                ctx.requested_model = target
                return payload | {"model": target}
        return payload

    def status(self):
        return {"name": self.name, "rules": len(self.rules)}


class UsageMetricsPlugin(GatewayPlugin):
    """Track per-alias latency, token usage, successes, and errors (both sync and streamed)."""

    name = "usage_metrics"

    def __init__(self, options=None):
        self._lock = threading.Lock()
        self._aliases = {}

    def _bucket(self, alias):
        return self._aliases.setdefault(alias, {
            "requests": 0, "succeeded": 0, "failed": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0,
            "total_latency_ms": 0.0,
        })

    @staticmethod
    def _extract_tokens(result):
        if not isinstance(result, dict):
            return 0, 0, 0
        usage = result.get("usage")
        if isinstance(usage, dict):
            prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            comp = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
            cached = int(
                usage.get("cached_tokens")
                or usage.get("cache_read_input_tokens")
                or (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
                or (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
                or 0
            )
            return prompt, comp, cached
        meta = result.get("usageMetadata")
        if isinstance(meta, dict):
            return (
                int(meta.get("promptTokenCount") or 0),
                int(meta.get("candidatesTokenCount") or 0),
                int(meta.get("cachedContentTokenCount") or 0),
            )
        return 0, 0, 0

    def after_response(self, ctx, result):
        elapsed_ms = (time.monotonic() - ctx.started_at) * 1000.0
        prompt_tok, comp_tok, cached_tok = self._extract_tokens(result)
        with self._lock:
            b = self._bucket(ctx.alias or ctx.requested_model)
            b["requests"] += 1
            b["succeeded"] += 1
            b["prompt_tokens"] += prompt_tok
            b["completion_tokens"] += comp_tok
            b["cached_tokens"] += cached_tok
            b["total_latency_ms"] += elapsed_ms
        ctx.metadata["_metrics_counted_req"] = True
        ctx.metadata["_metrics_counted_tokens"] = (prompt_tok, comp_tok, cached_tok)
        return result

    def on_usage(self, ctx, record):
        if not isinstance(record, dict):
            return
        p_rec = int(record.get("prompt_tokens") or 0)
        c_rec = int(record.get("completion_tokens") or 0)
        k_rec = int(record.get("cached_tokens") or 0)
        counted_p, counted_c, counted_k = ctx.metadata.get("_metrics_counted_tokens", (0, 0, 0))
        delta_p = max(0, p_rec - counted_p)
        delta_c = max(0, c_rec - counted_c)
        delta_k = max(0, k_rec - counted_k)
        already = bool(ctx.metadata.get("_metrics_counted_req"))
        if already and not (delta_p or delta_c or delta_k):
            return
        with self._lock:
            b = self._bucket(ctx.alias or ctx.requested_model or str(record.get("alias") or "unknown"))
            if not already:
                status = int(record.get("status") or 200)
                b["requests"] += 1
                if 200 <= status < 300:
                    b["succeeded"] += 1
                else:
                    b["failed"] += 1
                b["total_latency_ms"] += float(record.get("latency_ms") or 0.0)
                ctx.metadata["_metrics_counted_req"] = True
            b["prompt_tokens"] += delta_p
            b["completion_tokens"] += delta_c
            b["cached_tokens"] += delta_k
        ctx.metadata["_metrics_counted_tokens"] = (counted_p + delta_p, counted_c + delta_c, counted_k + delta_k)

    def on_error(self, ctx, status, reason):
        elapsed_ms = (time.monotonic() - ctx.started_at) * 1000.0
        with self._lock:
            b = self._bucket(ctx.alias or ctx.requested_model or "unknown")
            b["requests"] += 1
            b["failed"] += 1
            b["total_latency_ms"] += elapsed_ms
        ctx.metadata["_metrics_counted_req"] = True

    def status(self):
        with self._lock:
            summary = {}
            for alias, b in self._aliases.items():
                avg = round(b["total_latency_ms"] / b["requests"], 1) if b["requests"] else 0.0
                summary[alias] = {
                    "requests": b["requests"], "succeeded": b["succeeded"], "failed": b["failed"],
                    "prompt_tokens": b["prompt_tokens"], "completion_tokens": b["completion_tokens"],
                    "cached_tokens": b["cached_tokens"],
                    "avg_latency_ms": avg,
                }
            return {"name": self.name, "aliases": summary}


class RateLimitPlugin(GatewayPlugin):
    """Per-alias sliding 60-second RPM limiter to protect upstream quota windows."""

    name = "rate_limit"

    def __init__(self, options):
        default_rpm = options.get("rpm", 60)
        if type(default_rpm) is not int or default_rpm < 1:
            raise ValueError("rate_limit rpm must be a positive integer")
        per_alias = options.get("per_alias", {})
        if not isinstance(per_alias, dict) or any(type(v) is not int or v < 1 for v in per_alias.values()):
            raise ValueError("rate_limit per_alias values must be positive integers")
        self.default_rpm = default_rpm
        self.per_alias = dict(per_alias)
        self._request_marker = object()
        self._lock = threading.Lock()
        self._windows = {}

    def before_upstream(self, ctx, outgoing_headers, upstream_body):
        if self._request_marker in vars(ctx).setdefault("_rpm_counted", set()):
            return outgoing_headers, upstream_body
        alias = ctx.alias or ctx.requested_model
        limit = self.per_alias.get(alias, self.default_rpm)
        now = time.monotonic()
        with self._lock:
            q = self._windows.setdefault(alias, deque())
            while q and q[0] <= now - 60.0:
                q.popleft()
            if len(q) >= limit:
                raise PluginError(429, f"gateway rate_limit exceeded for {alias} ({limit} rpm)")
            q.append(now)
        vars(ctx).setdefault("_rpm_counted", set()).add(self._request_marker)
        return outgoing_headers, upstream_body

    def status(self):
        return {"name": self.name, "default_rpm": self.default_rpm, "per_alias": dict(self.per_alias)}


@dataclass
class _SSEDeltaSlot:
    """Single streaming text/JSON delta slot addressed by an isolated `(index, channel)` key."""

    channel_key: tuple
    container: dict
    field: str
    text: str
    json_escape: bool
    is_terminal: bool


class PrivacyGuardPlugin(GatewayPlugin):
    """Local L1 + optional L2 privacy detection and reversible semantic masking plugin (v2).

    Features:
    - Modes: `off`, `block`, `redact`, `mask`.
    - Protocol-safe content-field whitelist scanning (never masks `tool_call_id`/`tool_use_id`/`call_id`).
    - Session-scoped deterministic semantic placeholders (`{{SECRET_<8hex>}}`, `{{PII_*_<8hex>}}`)
      preserving multi-turn Prompt Cache hit rates while keeping reverse maps strictly per-request.
    - Failover idempotency (`ctx.metadata["privacy_scanned"]`) avoiding duplicate scans/counts.
    - Four-protocol per-channel SSE streaming restoration state machine (OpenAI Chat, Anthropic
      Messages, OpenAI Responses, Google Gemini) with JSON-string-inner escaping for streamed tool
      argument chunks (`tool_calls[].function.arguments`, `input_json_delta`, `function_call_arguments.delta`).
    """

    name = "privacy_guard"
    MAX_REQUEST_VAULT = PrivacyEngine.MAX_REQUEST_VAULT
    MAX_SSE_LINE_BYTES = MAX_SSE_LINE_BYTES

    def __init__(
        self,
        options=None,
        *,
        state_dir=None,
        seed_path=None,
        model_dir=None,
        worker_command=None,
        python_executable=None,
        pf_serve_bin=None,
        pf_serve_model=None,
        extra_args=None,
        _from_config=False,
    ):
        opts = options or {}
        if not isinstance(opts, dict):
            raise ValueError("privacy_guard options must be an object")

        unmask_in_tool_calls = opts.get("unmask_in_tool_calls", False)
        if not isinstance(unmask_in_tool_calls, bool):
            raise ValueError("privacy_guard unmask_in_tool_calls must be a boolean")
        self.unmask_in_tool_calls = unmask_in_tool_calls
        max_sse_line_bytes = opts.get("max_sse_line_bytes", MAX_SSE_LINE_BYTES)
        if type(max_sse_line_bytes) is not int or not (1024 <= max_sse_line_bytes <= MAX_SSE_LINE_BYTES):
            raise ValueError(f"privacy_guard max_sse_line_bytes must be an integer between 1024 and {MAX_SSE_LINE_BYTES}")
        self.max_sse_line_bytes = max_sse_line_bytes

        raw_l2_options = opts.get("l2_options")
        if raw_l2_options is not None and not isinstance(raw_l2_options, dict):
            raise ValueError("privacy_guard l2_options must be an object")
        l2_options_dict = dict(raw_l2_options or {})

        for container in (opts, l2_options_dict):
            for forbidden_key in _FORBIDDEN_PRIVACY_COMMAND_KEYS:
                if forbidden_key in container and container[forbidden_key] is not None:
                    raise ValueError(
                        f"privacy_guard config forbids untrusted command option: {forbidden_key}"
                    )
            if _from_config or state_dir is not None:
                for path_key in _PRIVACY_PATH_OVERRIDE_KEYS:
                    if path_key in container and container[path_key] is not None:
                        raise ValueError(
                            f"privacy_guard config forbids untrusted path option: {path_key}"
                        )

        # Reject any unknown/untrusted field inside l2_options to prevent command/env smuggling.
        for l2_key, l2_val in l2_options_dict.items():
            if l2_val is None:
                continue
            if l2_key not in _SAFE_PRIVACY_L2_OPTION_KEYS:
                raise ValueError(
                    f"privacy_guard l2_options forbids untrusted option: {l2_key}"
                )

        mode = opts.get("mode", "block")
        if mode not in {"off", "block", "redact", "mask"}:
            raise ValueError("privacy_guard mode must be 'off', 'block', 'redact', or 'mask'")
        self.mode = mode

        hmac_seed = opts.get("hmac_seed")
        if hmac_seed is not None and not isinstance(hmac_seed, str):
            raise ValueError("privacy_guard hmac_seed must be a string")

        eff_state_dir = state_dir if state_dir is not None else opts.get("state_dir")
        eff_seed_path = seed_path if seed_path is not None else opts.get("seed_path")
        eff_model_dir = model_dir if model_dir is not None else opts.get("model_dir")
        for p_val in (eff_state_dir, eff_seed_path, eff_model_dir, pf_serve_model):
            if p_val is not None:
                p_obj = Path(p_val)
                if ".." in p_obj.parts:
                    raise ValueError("privacy_guard path option must not contain traversal segments")
                if p_obj.is_symlink():
                    raise ValueError("privacy_guard path option must not be a symlink")

        categories = (
            opts["categories"] if "categories" in opts else (
                opts["enabled_categories"] if "enabled_categories" in opts else opts.get("entities")
            )
        )
        allowlist = opts.get("allowlist")
        denylist = opts.get("denylist")
        custom_labels = opts.get("custom_labels")
        fail_mode = opts.get("fail_mode", "open")
        l2_timeout_s = opts.get("l2_timeout_s", 2.0)
        cache_max_entries = opts.get("cache_max_entries", 2048)

        l2_backend_opt = opts.get("l2_backend")
        l2_extra = {}
        for k in _SAFE_PRIVACY_L2_OPTION_KEYS:
            if k in l2_options_dict and l2_options_dict[k] is not None:
                l2_extra[k] = l2_options_dict[k]
            elif k in opts and opts[k] is not None:
                l2_extra[k] = opts[k]
        if eff_model_dir is not None:
            l2_extra["model_dir"] = eff_model_dir

        has_trusted_cmd = any(
            v is not None for v in (worker_command, python_executable, pf_serve_bin, pf_serve_model, extra_args)
        )
        if worker_command is not None:
            l2_extra["worker_command"] = list(worker_command)
        if python_executable is not None:
            l2_extra["python_executable"] = python_executable
        if pf_serve_bin is not None:
            l2_extra["pf_serve_bin"] = pf_serve_bin
        if pf_serve_model is not None:
            l2_extra["pf_serve_model"] = pf_serve_model
        if extra_args is not None:
            l2_extra["extra_args"] = list(extra_args)

        l2_backend = create_pii_backend(
            l2_backend_opt,
            l2_extra,
            state_dir=eff_state_dir,
            allow_command_overrides=has_trusted_cmd,
        )

        self.engine = PrivacyEngine(
            mode=mode,
            hmac_seed=hmac_seed,
            seed_path=eff_seed_path,
            state_dir=eff_state_dir,
            categories=categories,
            allowlist=allowlist,
            denylist=denylist,
            custom_labels=custom_labels,
            l2_backend=l2_backend,
            fail_mode=fail_mode,
            l2_timeout_s=l2_timeout_s,
            cache_max_entries=cache_max_entries,
        )

    @staticmethod
    def _session_scope(ctx):
        if ctx is None:
            return "default"
        meta = getattr(ctx, "metadata", None)
        if isinstance(meta, dict):
            explicit = meta.get("privacy_session_scope")
            if isinstance(explicit, str) and explicit.strip():
                return explicit.strip()
        rt_id = getattr(ctx, "roundtable_id", "")
        if isinstance(rt_id, str) and rt_id.strip():
            return f"rt:{rt_id.strip()}"
        hdrs = getattr(ctx, "headers", None)
        if isinstance(hdrs, dict):
            lowered = {str(k).lower(): str(v) for k, v in hdrs.items() if v is not None}
            for hkey in ("x-avalon-session", "x-session-id", "x-conversation-id"):
                val = lowered.get(hkey, "").strip()
                if val:
                    return f"sess:{val[:128]}"
        if isinstance(meta, dict):
            auth_agent = meta.get("authenticated_agent")
            if isinstance(auth_agent, str) and auth_agent.strip():
                return f"agent:{auth_agent.strip().lower()}"
        agent = getattr(ctx, "agent", "")
        if isinstance(agent, str) and agent.strip():
            return f"agent:{agent.strip().lower()}"
        return "default"

    def _lookup_original(self, ctx, token):
        if ctx is None:
            return None
        local_map = ctx.metadata.get("privacy_mask_map")
        if not isinstance(local_map, dict):
            return None
        return local_map.get(token)

    def _unmask_str(self, ctx, text, *, json_escape=False):
        if not isinstance(text, str) or "{{" not in text:
            return text

        def _restore(match):
            token = match.group(0)
            original = self._lookup_original(ctx, token)
            if original is None:
                return token
            if json_escape:
                return json.dumps(original, ensure_ascii=False)[1:-1]
            return original

        return PLACEHOLDER_RE.sub(_restore, text)

    def _unmask_obj(self, ctx, value, *, parent_key=None):
        if not self.unmask_in_tool_calls:
            if parent_key in _TOOL_CALL_FIELD_KEYS:
                return value
            if isinstance(value, dict) and str(value.get("type")) in _TOOL_CALL_OBJECT_TYPES:
                return value
        if isinstance(value, str):
            use_json_escape = parent_key in {"arguments", "partial_json"}
            return self._unmask_str(ctx, value, json_escape=use_json_escape)
        if isinstance(value, list):
            return [self._unmask_obj(ctx, item) for item in value]
        if isinstance(value, dict):
            return {
                k: self._unmask_obj(ctx, v, parent_key=k if isinstance(k, str) else None)
                for k, v in value.items()
            }
        return value

    def _has_active_masks(self, ctx):
        return bool(ctx is not None and ctx.metadata.get("privacy_mask_map"))

    def before_upstream(self, ctx, outgoing_headers, upstream_body):
        if self.mode == "off":
            return outgoing_headers, upstream_body

        # Failover idempotency: never re-scan or double-count across upstream failover hops,
        # while still re-applying the existing replacement map if failover rebuilt the upstream body.
        if ctx is not None and ctx.metadata.get("privacy_scanned"):
            if self.mode == "mask":
                rev = ctx.metadata.get("privacy_reverse_map")
                if isinstance(rev, dict) and rev:
                    return outgoing_headers, self.engine.reapply_replacements(upstream_body, rev)
            elif self.mode == "redact":
                redacted_map = ctx.metadata.get("privacy_redacted_map")
                if isinstance(redacted_map, dict) and redacted_map:
                    return outgoing_headers, self.engine.reapply_replacements(upstream_body, redacted_map)
            return outgoing_headers, upstream_body

        mask_map = ctx.metadata.setdefault("privacy_mask_map", {}) if ctx is not None else {}
        reverse_map = ctx.metadata.setdefault("privacy_reverse_map", {}) if ctx is not None else {}
        redacted_values = set()

        try:
            transformed = self.engine.scan_payload(
                upstream_body,
                session_scope=self._session_scope(ctx),
                mask_map=mask_map,
                reverse_map=reverse_map,
                redacted_values=redacted_values,
                count_metrics=True,
            )
        except PrivacyBlockedError as exc:
            raise PluginError(400, str(exc)) from None
        except PrivacyBackendError as exc:
            raise PluginError(503, f"privacy_guard fail-closed: {exc}") from None

        if ctx is not None:
            ctx.metadata["privacy_scanned"] = True
            if redacted_values:
                ctx.metadata["privacy_redacted_map"] = {v: "[REDACTED]" for v in redacted_values}
        return outgoing_headers, transformed

    def after_response(self, ctx, result):
        if self.mode != "mask" or not self._has_active_masks(ctx):
            return result
        return self._unmask_obj(ctx, result)

    # -----------------------------------------------------------------------
    # Four-Protocol Per-Channel SSE Streaming Restoration State Machine
    # -----------------------------------------------------------------------

    @staticmethod
    def _extract_sse_delta_slots(parsed):
        """Extract all independent streaming delta slots from an SSE JSON frame across 4 protocols."""
        slots = []
        if not isinstance(parsed, dict):
            return slots

        # 1. OpenAI Chat Completions stream chunks
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices:
            for pos, ch in enumerate(choices):
                if not isinstance(ch, dict):
                    continue
                c_idx = ch.get("index", pos)
                delta = ch.get("delta")
                is_terminal = bool(ch.get("finish_reason") or parsed.get("usage"))
                if not isinstance(delta, dict):
                    continue
                for text_field in ("content", "reasoning_content", "reasoning"):
                    if isinstance(delta.get(text_field), str):
                        slots.append(_SSEDeltaSlot(
                            channel_key=("chat", c_idx, text_field),
                            container=delta,
                            field=text_field,
                            text=delta[text_field],
                            json_escape=False,
                            is_terminal=is_terminal,
                        ))
                tcalls = delta.get("tool_calls")
                if isinstance(tcalls, list):
                    for tc_pos, tc in enumerate(tcalls):
                        if not isinstance(tc, dict):
                            continue
                        tc_idx = tc.get("index", tc_pos)
                        fn = tc.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                            slots.append(_SSEDeltaSlot(
                                channel_key=("chat", c_idx, "tool_args", tc_idx),
                                container=fn,
                                field="arguments",
                                text=fn["arguments"],
                                json_escape=True,
                                is_terminal=is_terminal,
                            ))
            return slots

        # 2. Anthropic Messages stream chunks
        etype = parsed.get("type")
        if etype == "content_block_delta":
            b_idx = parsed.get("index", 0)
            delta = parsed.get("delta")
            if isinstance(delta, dict):
                dtype = delta.get("type")
                if dtype == "text_delta" and isinstance(delta.get("text"), str):
                    slots.append(_SSEDeltaSlot(
                        channel_key=("anthropic", b_idx, "text_delta"),
                        container=delta,
                        field="text",
                        text=delta["text"],
                        json_escape=False,
                        is_terminal=False,
                    ))
                elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
                    slots.append(_SSEDeltaSlot(
                        channel_key=("anthropic", b_idx, "thinking_delta"),
                        container=delta,
                        field="thinking",
                        text=delta["thinking"],
                        json_escape=False,
                        is_terminal=False,
                    ))
                elif dtype == "input_json_delta" and isinstance(delta.get("partial_json"), str):
                    slots.append(_SSEDeltaSlot(
                        channel_key=("anthropic", b_idx, "input_json_delta"),
                        container=delta,
                        field="partial_json",
                        text=delta["partial_json"],
                        json_escape=True,
                        is_terminal=False,
                    ))
            return slots

        # 3. OpenAI Responses stream chunks
        if etype == "response.output_text.delta" and isinstance(parsed.get("delta"), str):
            out_idx = parsed.get("output_index", 0)
            c_idx = parsed.get("content_index", 0)
            slots.append(_SSEDeltaSlot(
                channel_key=("responses", out_idx, c_idx, "output_text"),
                container=parsed,
                field="delta",
                text=parsed["delta"],
                json_escape=False,
                is_terminal=False,
            ))
            return slots
        if etype in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"} and isinstance(parsed.get("delta"), str):
            out_idx = parsed.get("output_index", 0)
            s_idx = parsed.get("summary_index", parsed.get("content_index", 0))
            slots.append(_SSEDeltaSlot(
                channel_key=("responses", out_idx, s_idx, etype),
                container=parsed,
                field="delta",
                text=parsed["delta"],
                json_escape=False,
                is_terminal=False,
            ))
            return slots
        if etype == "response.function_call_arguments.delta" and isinstance(parsed.get("delta"), str):
            out_idx = parsed.get("output_index", 0)
            item_id = parsed.get("item_id", "")
            slots.append(_SSEDeltaSlot(
                channel_key=("responses", out_idx, item_id, "function_call_arguments"),
                container=parsed,
                field="delta",
                text=parsed["delta"],
                json_escape=True,
                is_terminal=False,
            ))
            return slots

        # 4. Google Gemini stream chunks
        candidates = parsed.get("candidates")
        if isinstance(candidates, list) and candidates:
            for pos, cand in enumerate(candidates):
                if not isinstance(cand, dict):
                    continue
                c_idx = cand.get("index", pos)
                is_terminal = bool(cand.get("finishReason") or parsed.get("usageMetadata"))
                content = cand.get("content")
                parts = content.get("parts") if isinstance(content, dict) else None
                if isinstance(parts, list):
                    for p_idx, part in enumerate(parts):
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            ch_name = "thought" if part.get("thought") else "text"
                            slots.append(_SSEDeltaSlot(
                                channel_key=("gemini", c_idx, p_idx, ch_name),
                                container=part,
                                field="text",
                                text=part["text"],
                                json_escape=False,
                                is_terminal=is_terminal,
                            ))
            return slots

        return slots

    @staticmethod
    def _build_flush_template(parsed, slot):
        """Construct a minimal clean single-channel SSE JSON frame for flushing buffered tails."""
        proto = slot.channel_key[0]
        if proto == "chat":
            base = {k: parsed[k] for k in ("id", "object", "created", "model") if k in parsed}
            c_idx = slot.channel_key[1]
            if slot.channel_key[2] == "tool_args":
                tc_idx = slot.channel_key[3]
                delta = {"tool_calls": [{"index": tc_idx, "function": {"arguments": ""}}]}
            else:
                delta = {slot.channel_key[2]: ""}
            base["choices"] = [{"index": c_idx, "delta": delta, "finish_reason": None}]
            return base
        if proto == "anthropic":
            tmpl = copy.deepcopy(parsed)
            if isinstance(tmpl.get("delta"), dict):
                tmpl["delta"][slot.field] = ""
            return tmpl
        if proto == "responses":
            tmpl = copy.deepcopy(parsed)
            tmpl[slot.field] = ""
            return tmpl
        if proto == "gemini":
            c_idx = slot.channel_key[1]
            part = {"text": ""}
            if slot.channel_key[3] == "thought":
                part["thought"] = True
            return {"candidates": [{"index": c_idx, "content": {"role": "model", "parts": [part]}}]}
        return None

    def _sse_channels(self, ctx):
        return ctx.metadata.setdefault("_mask_sse_channels", {})

    def _flush_channel_entries(self, ctx, predicate=None, *, eol="\n\n"):
        channels = ctx.metadata.get("_mask_sse_channels")
        if not isinstance(channels, dict) or not channels:
            return ""
        keys = [k for k in list(channels) if predicate is None or predicate(k)]
        if not keys:
            return ""
        emitted_parts = []
        for key in keys:
            entry = channels.pop(key, None)
            if not isinstance(entry, dict):
                continue
            pending = entry.get("pending", "")
            if not pending:
                continue
            restored = self._unmask_str(ctx, pending, json_escape=bool(entry.get("json_escape")))
            event_hdr = entry.get("event_header") or ""
            template = entry.get("template")
            if isinstance(template, dict):
                frame = copy.deepcopy(template)
                frame_slots = self._extract_sse_delta_slots(frame)
                matched = next((s for s in frame_slots if s.channel_key == key), None)
                if matched is None and frame_slots:
                    matched = frame_slots[0]
                if matched is not None:
                    matched.container[matched.field] = restored
                    emitted_parts.append(
                        event_hdr + "data: " + json.dumps(frame, ensure_ascii=False, allow_nan=False) + eol
                    )
                    continue
            emitted_parts.append(
                event_hdr
                + "data: "
                + json.dumps(
                    {"choices": [{"index": 0, "delta": {"content": restored}}]},
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + eol
            )
        return "".join(emitted_parts)

    def _flush_predicate_for_frame(self, parsed, active_slot_keys):
        """Return a channel predicate for pending buffers that must flush BEFORE this SSE frame."""
        if not isinstance(parsed, dict):
            return None

        # OpenAI Chat terminal frame (e.g., finish_reason with empty delta, or usage-only frame)
        choices = parsed.get("choices")
        if isinstance(choices, list):
            if not choices and parsed.get("usage"):
                return lambda k: k[0] == "chat" and k not in active_slot_keys
            terminal_indices = {
                ch.get("index", pos)
                for pos, ch in enumerate(choices)
                if isinstance(ch, dict) and ch.get("finish_reason")
            }
            if terminal_indices:
                return lambda k: k[0] == "chat" and k[1] in terminal_indices and k not in active_slot_keys

        etype = parsed.get("type")
        # Anthropic block/message stop events
        if etype == "content_block_stop":
            b_idx = parsed.get("index", 0)
            return lambda k: k[0] == "anthropic" and k[1] == b_idx
        if etype in {"message_delta", "message_stop"}:
            return lambda k: k[0] == "anthropic"

        # OpenAI Responses done/completed events
        if etype == "response.output_text.done":
            out_idx = parsed.get("output_index", 0)
            c_idx = parsed.get("content_index", 0)
            return lambda k: k == ("responses", out_idx, c_idx, "output_text")
        if etype == "response.function_call_arguments.done":
            out_idx = parsed.get("output_index", 0)
            item_id = parsed.get("item_id", "")
            return lambda k: k[0] == "responses" and k[1] == out_idx and k[3] == "function_call_arguments" and (not item_id or k[2] == item_id)
        if etype == "response.output_item.done":
            out_idx = parsed.get("output_index", 0)
            return lambda k: k[0] == "responses" and k[1] == out_idx
        if etype in {"response.completed", "response.incomplete", "response.failed"}:
            return lambda k: k[0] == "responses"

        # Google Gemini terminal frame
        candidates = parsed.get("candidates")
        if isinstance(candidates, list):
            term_c = {
                cand.get("index", pos)
                for pos, cand in enumerate(candidates)
                if isinstance(cand, dict) and (cand.get("finishReason") or parsed.get("usageMetadata"))
            }
            if term_c:
                return lambda k: k[0] == "gemini" and k[1] in term_c and k not in active_slot_keys

        return None

    def _unmask_sse_line(self, ctx, line):
        # Hold `event:` line paired with its following `data:` line so pre-flushed frames
        # never interleave between an `event:` header and its `data:` body.
        if line.startswith("event:"):
            header = ctx.metadata.get("_mask_sse_event_hdr", "") + line
            if len(header.encode("utf-8")) > self.max_sse_line_bytes:
                ctx.metadata.pop("_mask_sse_event_hdr", None)
                raise PluginError(502, "SSE event header limit exceeded")
            ctx.metadata["_mask_sse_event_hdr"] = header
            return ""

        if line.startswith("data:"):
            event_hdr = ctx.metadata.pop("_mask_sse_event_hdr", "")
            raw_data = line[5:].lstrip(" ")
            stripped = raw_data.rstrip("\r\n")
            eol = raw_data[len(stripped):] or "\n"
            if stripped == "[DONE]":
                flushed = self._flush_channel_entries(ctx, None, eol="\n\n")
                return flushed + event_hdr + line
            if stripped:
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    if not self.unmask_in_tool_calls and _RAW_TOOL_CALL_HINT_RE.search(line):
                        return event_hdr + line
                    return event_hdr + self._unmask_str(ctx, line)

                raw_slots = self._extract_sse_delta_slots(parsed)
                active_keys = {s.channel_key for s in raw_slots}
                pre_flush_pred = self._flush_predicate_for_frame(parsed, active_keys)
                pre_flushed = self._flush_channel_entries(ctx, pre_flush_pred, eol="\n\n") if pre_flush_pred else ""

                if raw_slots:
                    # Save original delta texts, clear them before unmasking any sibling fields.
                    saved_texts = {}
                    for slot in raw_slots:
                        saved_texts[slot.channel_key] = slot.text
                        slot.container[slot.field] = ""

                    parsed = self._unmask_obj(ctx, parsed)
                    slots_after = self._extract_sse_delta_slots(parsed)
                    channels = self._sse_channels(ctx)

                    for slot in slots_after:
                        if slot.json_escape and not self.unmask_in_tool_calls:
                            slot.container[slot.field] = saved_texts.get(slot.channel_key, slot.text)
                            continue
                        delta_text = saved_texts.get(slot.channel_key, slot.text)
                        prev = channels.get(slot.channel_key, {}).get("pending", "")
                        combined = prev + delta_text
                        replaced = self._unmask_str(ctx, combined, json_escape=slot.json_escape)
                        if not slot.is_terminal:
                            tail_pos = find_partial_placeholder_tail(replaced)
                            if tail_pos is not None:
                                slot.container[slot.field] = replaced[:tail_pos]
                                channels[slot.channel_key] = {
                                    "pending": replaced[tail_pos:],
                                    "template": self._build_flush_template(parsed, slot),
                                    "event_header": event_hdr,
                                    "json_escape": slot.json_escape,
                                }
                                continue
                        channels.pop(slot.channel_key, None)
                        slot.container[slot.field] = replaced

                    return (
                        pre_flushed
                        + event_hdr
                        + "data: "
                        + json.dumps(parsed, ensure_ascii=False, allow_nan=False)
                        + eol
                    )

                restored = self._unmask_obj(ctx, parsed)
                return (
                    pre_flushed
                    + event_hdr
                    + "data: "
                    + json.dumps(restored, ensure_ascii=False, allow_nan=False)
                    + eol
                )
            return event_hdr + line

        # Blank line or comment line: flush any stray event header if present.
        if line in ("\n", "\r\n"):
            event_hdr = ctx.metadata.pop("_mask_sse_event_hdr", "")
            return event_hdr + line
        return self._unmask_str(ctx, line)

    def on_stream_event(self, ctx, chunk):
        if self.mode != "mask" or not self._has_active_masks(ctx):
            return chunk
        if not isinstance(chunk, (bytes, bytearray)):
            return chunk
        if ctx is None:
            return bytes(chunk)

        decoder = ctx.metadata.get("_mask_utf8_decoder")
        if decoder is None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            ctx.metadata["_mask_utf8_decoder"] = decoder
        is_eof = len(chunk) == 0
        decoded = decoder.decode(bytes(chunk), final=is_eof)
        carry = ctx.metadata.get("_mask_stream_carry", "")
        text = carry + decoded
        if any(len(line.encode("utf-8")) > self.max_sse_line_bytes for line in text.split("\n")):
            ctx.metadata["_mask_stream_carry"] = ""
            ctx.metadata.pop("_mask_sse_event_hdr", None)
            raise PluginError(502, f"SSE line limit exceeded ({self.max_sse_line_bytes} bytes)")
        if not text:
            ctx.metadata["_mask_stream_carry"] = ""
            if is_eof:
                flushed = self._flush_channel_entries(ctx, None, eol="\n\n")
                stray_hdr = ctx.metadata.pop("_mask_sse_event_hdr", "")
                tail_out = flushed + stray_hdr
                return tail_out.encode("utf-8") if tail_out else b""
            return b""

        # Detect SSE-framed chunks so JSON strings stay strictly valid JSON after restoration.
        # Hold back tiny initial fragments (e.g. b"da") until we have enough bytes to classify SSE vs raw text.
        is_sse = ctx.metadata.get("_mask_stream_sse")
        if is_sse is None:
            sse_prefixes = ("data:", "event:", ":")
            if text.startswith(sse_prefixes) or ("\ndata:" in text) or ("\nevent:" in text):
                is_sse = True
                if "\n" in text or is_eof:
                    ctx.metadata["_mask_stream_sse"] = True
            elif not is_eof and "\n" not in text and any(p.startswith(text) for p in sse_prefixes):
                ctx.metadata["_mask_stream_carry"] = text
                return b""
            else:
                is_sse = False
                if "\n" in text or is_eof or len(text) >= 6:
                    ctx.metadata["_mask_stream_sse"] = False

        if is_sse:
            if not is_eof and "\n" not in text:
                ctx.metadata["_mask_stream_carry"] = text
                return b""
            lines = text.splitlines(keepends=True)
            if not is_eof and lines and not lines[-1].endswith("\n"):
                ctx.metadata["_mask_stream_carry"] = lines.pop()
            else:
                ctx.metadata["_mask_stream_carry"] = ""
            out = "".join(self._unmask_sse_line(ctx, line) for line in lines)
            if is_eof:
                flushed = self._flush_channel_entries(ctx, None, eol="\n\n")
                stray_hdr = ctx.metadata.pop("_mask_sse_event_hdr", "")
                out += flushed + stray_hdr
            return out.encode("utf-8")

        # Non-SSE raw text stream: hold back any partial trailing placeholder prefix until next chunk.
        if is_eof:
            ctx.metadata["_mask_stream_carry"] = ""
            return self._unmask_str(ctx, text).encode("utf-8")
        replaced = self._unmask_str(ctx, text)
        tail_pos = find_partial_placeholder_tail(replaced)
        if tail_pos is not None:
            ctx.metadata["_mask_stream_carry"] = replaced[tail_pos:]
            emit = replaced[:tail_pos]
        else:
            ctx.metadata["_mask_stream_carry"] = ""
            emit = replaced
        return emit.encode("utf-8")

    def status(self):
        return {"name": self.name, **self.engine.status()}

    def close(self):
        self.engine.close()


class HeaderInjectPlugin(GatewayPlugin):
    """Attach explicit non-credential headers (e.g. HTTP-Referer / X-Title) on upstream calls."""

    name = "header_inject"

    def __init__(self, options):
        headers = options.get("headers", {})
        if not isinstance(headers, dict) or not headers:
            raise ValueError("header_inject plugin requires a non-empty headers object")
        cleaned = {}
        for k, v in headers.items():
            if not isinstance(k, str) or not isinstance(v, str) or not k.strip():
                raise ValueError("header_inject keys and values must be strings")
            if k.strip().lower() in FORBIDDEN_INJECT_HEADERS or any(c in k + v for c in "\r\n"):
                raise ValueError(f"header_inject forbids header: {k}")
            cleaned[k.strip()] = v.strip()
        self.headers = cleaned
        self.aliases = set(options.get("aliases", [])) if options.get("aliases") else None

    def before_upstream(self, ctx, outgoing_headers, upstream_body):
        if self.aliases is None or ctx.alias in self.aliases:
            merged = dict(outgoing_headers)
            merged.update(self.headers)
            return merged, upstream_body
        return outgoing_headers, upstream_body

    def status(self):
        return {"name": self.name, "headers": sorted(self.headers)}


class AuditLogPlugin(GatewayPlugin):
    """Append metadata-only JSONL records (never prompts or API keys), rejecting symlinks and traversal."""

    name = "audit_log"

    @staticmethod
    def _assert_no_symlinks_under_base(candidate, base, base_real):
        cur = candidate
        while True:
            if cur == base or Path(os.path.realpath(cur)) == base_real or cur.parent == cur:
                break
            if cur.is_symlink():
                raise ValueError(f"audit_log refuses symlink path: {cur}")
            cur = cur.parent

    def __init__(self, options, *, state_dir=None):
        raw_path = options.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            raise ValueError("audit_log plugin requires a valid file path")
        parsed = Path(raw_path.strip())
        if ".." in parsed.parts:
            raise ValueError("audit_log path must not contain path traversal segments")

        self._state_base = None
        self._state_root_real = None
        if state_dir is not None:
            base = Path(state_dir)
            if base.is_symlink():
                raise ValueError("audit_log state_dir must not be a symlink")
            base_real = Path(os.path.realpath(base))
            candidate = parsed if parsed.is_absolute() else (base / parsed)
            cand_real = Path(os.path.realpath(candidate))
            parent_real = Path(os.path.realpath(candidate.parent))
            if cand_real == base_real or not cand_real.is_relative_to(base_real):
                raise ValueError("audit_log path must stay within state_dir")
            if parent_real != base_real and not parent_real.is_relative_to(base_real):
                raise ValueError("audit_log parent directory must stay within state_dir")
            # Check candidate and every intermediate directory strictly inside base for symlinks
            # (never walks above base_real, avoiding macOS /var -> /private/var false positives).
            self._assert_no_symlinks_under_base(candidate, base, base_real)
            self._state_base = base
            self._state_root_real = base_real
            self.path = candidate
        else:
            if parsed.is_symlink() or parsed.parent.is_symlink():
                raise ValueError(f"audit_log refuses symlink path: {parsed}")
            self.path = parsed

        if self.path.exists() and self.path.is_dir():
            raise ValueError("audit_log path must refer to a file, not a directory")
        self._lock = threading.Lock()

    def _validate_target_before_write(self):
        if self._state_root_real is not None and self._state_base is not None:
            if self._state_base.is_symlink():
                raise ValueError(f"audit_log state_dir must not be a symlink: {self._state_base}")
            cand_real = Path(os.path.realpath(self.path))
            if cand_real == self._state_root_real or not cand_real.is_relative_to(self._state_root_real):
                raise ValueError("audit_log path escaped state_dir")
            self._assert_no_symlinks_under_base(self.path, self._state_base, self._state_root_real)
        elif self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError(f"audit_log refuses symlink path: {self.path}")

    def _write(self, ctx, outcome, detail=""):
        record = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "alias": ctx.alias or ctx.requested_model,
            "protocol": ctx.protocol,
            "upstream": ctx.upstream_name or str(ctx.upstream_index),
            "outcome": outcome,
            "status": ctx.status,
            "latency_ms": round((time.monotonic() - ctx.started_at) * 1000.0, 1),
        }
        if detail:
            record["detail"] = detail[:120]
        self._validate_target_before_write()
        ensure_private_dir(self.path.parent, parents=True, exist_ok=True)
        line_bytes = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        with self._lock:
            self._validate_target_before_write()
            try:
                fd = os.open(os.fspath(self.path), flags, 0o600)
            except OSError as exc:
                if exc.errno in (getattr(errno, "ELOOP", -1), getattr(errno, "EMLINK", -1)):
                    raise ValueError(f"audit_log refuses symlink path: {self.path}") from exc
                raise
            try:
                handle = os.fdopen(fd, "ab")
            except BaseException:
                os.close(fd)
                raise
            with handle:
                handle.write(line_bytes)
                handle.flush()
            ensure_private_file_permissions(self.path, 0o600)

    def after_response(self, ctx, result):
        ctx.status = 200
        self._write(ctx, "ok")
        return result

    def on_error(self, ctx, status, reason):
        ctx.status = status
        self._write(ctx, "error", str(reason))

    def status(self):
        return {"name": self.name, "configured": True, "filename": self.path.name}


_SAFE_AGENT_FILE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class AgentBudgetPlugin(GatewayPlugin):
    """Per-agent & per-key sliding 60s RPM limiter, daily token budget, and revocation circuit breaker.

    Identity resolution prioritizes cryptographically authenticated `ctx.metadata["authenticated_agent"]`
    (written by gateway multi-key auth) and only falls back to request-header `ctx.agent` when no key
    identity is present. Supports per-key `rpm_limit` and `daily_token_limit` overrides via metadata.
    """

    name = "agent_budget"

    def __init__(self, options=None):
        opts = options or {}
        if not isinstance(opts, dict):
            raise ValueError("agent_budget options must be an object")

        default_rpm = opts.get("default_rpm")
        if default_rpm is not None and (type(default_rpm) is not int or default_rpm < 1):
            raise ValueError("agent_budget default_rpm must be a positive integer")
        self.default_rpm = default_rpm

        per_agent_rpm = opts.get("per_agent_rpm") or {}
        if not isinstance(per_agent_rpm, dict) or any(
            not isinstance(k, str) or not k.strip() or type(v) is not int or v < 1
            for k, v in per_agent_rpm.items()
        ):
            raise ValueError("agent_budget per_agent_rpm values must map agent names to positive integers")
        self.per_agent_rpm = {k.strip().lower(): v for k, v in per_agent_rpm.items()}

        default_daily = opts.get("default_daily_tokens")
        if default_daily is not None and (type(default_daily) is not int or default_daily < 1):
            raise ValueError("agent_budget default_daily_tokens must be a positive integer")
        self.default_daily_tokens = default_daily

        per_agent_daily = opts.get("per_agent_daily_tokens") or {}
        if not isinstance(per_agent_daily, dict) or any(
            not isinstance(k, str) or not k.strip() or type(v) is not int or v < 1
            for k, v in per_agent_daily.items()
        ):
            raise ValueError("agent_budget per_agent_daily_tokens values must map agent names to positive integers")
        self.per_agent_daily_tokens = {k.strip().lower(): v for k, v in per_agent_daily.items()}

        revoked = opts.get("revoked_agents") or []
        if not isinstance(revoked, (list, tuple, set)) or any(not isinstance(a, str) or not a.strip() for a in revoked):
            raise ValueError("agent_budget revoked_agents must be a list of non-empty agent names")
        self.revoked_agents = {a.strip().lower() for a in revoked}

        rev_dir = opts.get("revocation_dir")
        if rev_dir is not None:
            if not isinstance(rev_dir, (str, Path)) or not str(rev_dir).strip():
                raise ValueError("agent_budget revocation_dir must be a non-empty path")
            self.revocation_dir = Path(rev_dir)
        else:
            self.revocation_dir = None

        self._lock = threading.Lock()
        self._windows = {}
        self._request_marker = object()
        self._key_windows = {}
        self._day = self._utc_day()
        self._daily_tokens = {}
        self._key_daily_tokens = {}

    @staticmethod
    def _utc_day():
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    @staticmethod
    def _normalize_agent(ctx):
        """Prefer authenticated key identity in `ctx.metadata['authenticated_agent']`; fall back to `ctx.agent`."""
        if ctx is None:
            return "unknown"
        meta = getattr(ctx, "metadata", None)
        if isinstance(meta, dict):
            auth_agent = meta.get("authenticated_agent")
            if isinstance(auth_agent, str) and auth_agent.strip():
                return auth_agent.strip().lower()
        raw = getattr(ctx, "agent", None)
        if not isinstance(raw, str) or not raw.strip():
            return "unknown"
        return raw.strip().lower()

    @staticmethod
    def _key_overrides(ctx):
        """Extract `(key_id, key_rpm_limit, key_daily_token_limit)` from `ctx.metadata` when present."""
        if ctx is None or not isinstance(getattr(ctx, "metadata", None), dict):
            return None, None, None
        meta = ctx.metadata
        raw_kid = meta.get("authenticated_key_id")
        key_id = raw_kid.strip().lower() if isinstance(raw_kid, str) and raw_kid.strip() else None

        raw_rpm = meta.get("key_rpm_limit")
        if raw_rpm is None:
            raw_rpm = meta.get("rpm_limit")
        rpm_override = raw_rpm if (type(raw_rpm) is int and raw_rpm >= 1) else None

        raw_daily = meta.get("key_daily_token_limit")
        if raw_daily is None:
            raw_daily = meta.get("daily_token_limit")
        daily_override = raw_daily if (type(raw_daily) is int and raw_daily >= 1) else None

        return key_id, rpm_override, daily_override

    def _is_revoked(self, identity):
        if not identity:
            return False
        if identity in self.revoked_agents:
            return True
        if self.revocation_dir is not None and _SAFE_AGENT_FILE_RE.fullmatch(identity):
            marker = self.revocation_dir / f"{identity}.revoked"
            try:
                if marker.exists():
                    return True
            except OSError:
                return False
        return False

    def _rollover_locked(self):
        today = self._utc_day()
        if self._day != today:
            self._day = today
            self._daily_tokens.clear()
            self._key_daily_tokens.clear()

    def before_upstream(self, ctx, outgoing_headers, upstream_body):
        agent = self._normalize_agent(ctx)
        key_id, key_rpm_override, key_daily_override = self._key_overrides(ctx)
        if self._is_revoked(agent) or (key_id and self._is_revoked(key_id)):
            raise PluginError(403, f"agent {agent} is revoked by gateway circuit breaker")

        now = time.monotonic()
        with self._lock:
            self._rollover_locked()
            agent_daily_limit = self.per_agent_daily_tokens.get(agent, self.default_daily_tokens)
            if agent_daily_limit is not None and self._daily_tokens.get(agent, 0) >= agent_daily_limit:
                raise PluginError(429, f"agent {agent} exceeded daily token budget ({agent_daily_limit})")

            if key_daily_override is not None:
                effective_daily_limit = (
                    min(agent_daily_limit, key_daily_override)
                    if agent_daily_limit is not None
                    else key_daily_override
                )
                used_key_tokens = (
                    self._key_daily_tokens.get(key_id, 0)
                    if key_id
                    else self._daily_tokens.get(agent, 0)
                )
                if used_key_tokens >= effective_daily_limit:
                    raise PluginError(
                        429,
                        f"agent {agent} exceeded key daily token budget ({effective_daily_limit})",
                    )

            already_counted = ctx is not None and self._request_marker in vars(ctx).setdefault("_rpm_counted", set())
            if not already_counted:
                agent_rpm_limit = self.per_agent_rpm.get(agent, self.default_rpm)
                effective_key_rpm = (
                    min(agent_rpm_limit, key_rpm_override)
                    if (agent_rpm_limit is not None and key_rpm_override is not None)
                    else key_rpm_override
                )

                agent_q = (
                    self._windows.setdefault(agent, deque())
                    if (agent_rpm_limit is not None or (effective_key_rpm is not None and not key_id))
                    else None
                )
                key_q = (
                    self._key_windows.setdefault(key_id, deque())
                    if (effective_key_rpm is not None and key_id)
                    else None
                )

                if agent_q is not None:
                    while agent_q and agent_q[0] <= now - 60.0:
                        agent_q.popleft()
                if key_q is not None:
                    while key_q and key_q[0] <= now - 60.0:
                        key_q.popleft()

                # Check BOTH agent/global limit and effective key limit BEFORE recording timestamps.
                if agent_rpm_limit is not None and agent_q is not None and len(agent_q) >= agent_rpm_limit:
                    raise PluginError(429, f"agent {agent} exceeded rate limit ({agent_rpm_limit} rpm)")
                if effective_key_rpm is not None:
                    target_q = key_q if key_q is not None else agent_q
                    if target_q is not None and len(target_q) >= effective_key_rpm:
                        raise PluginError(429, f"agent {agent} exceeded rate limit ({effective_key_rpm} rpm)")

                enforced = False
                if agent_q is not None:
                    agent_q.append(now)
                    enforced = True
                if key_q is not None:
                    key_q.append(now)
                    enforced = True
                if enforced and ctx is not None:
                    vars(ctx).setdefault("_rpm_counted", set()).add(self._request_marker)
        return outgoing_headers, upstream_body

    def _record_tokens(self, ctx, total):
        # Both hooks report totals for this request. A final usage record may
        # include more tokens than the provider's initial response.
        already = vars(ctx).setdefault("_tokens_counted", {}).get(self._request_marker, 0) if ctx is not None else 0
        delta = total - already
        if delta <= 0:
            return
        agent = self._normalize_agent(ctx)
        key_id, _, _ = self._key_overrides(ctx)
        with self._lock:
            self._rollover_locked()
            self._daily_tokens[agent] = self._daily_tokens.get(agent, 0) + delta
            if key_id:
                self._key_daily_tokens[key_id] = self._key_daily_tokens.get(key_id, 0) + delta
            if ctx is not None:
                vars(ctx).setdefault("_tokens_counted", {})[self._request_marker] = total

    def after_response(self, ctx, result):
        prompt_tok, comp_tok, _ = UsageMetricsPlugin._extract_tokens(result)
        total = max(0, prompt_tok) + max(0, comp_tok)
        self._record_tokens(ctx, total)
        return result

    def on_usage(self, ctx, record):
        if not isinstance(record, dict):
            return
        total = max(0, int(record.get("prompt_tokens") or 0)) + max(0, int(record.get("completion_tokens") or 0))
        self._record_tokens(ctx, total)

    def status(self):
        with self._lock:
            self._rollover_locked()
            return {
                "name": self.name,
                "default_rpm": self.default_rpm,
                "per_agent_rpm": dict(self.per_agent_rpm),
                "default_daily_tokens": self.default_daily_tokens,
                "per_agent_daily_tokens": dict(self.per_agent_daily_tokens),
                "daily_tokens_used": dict(self._daily_tokens),
                "revoked_agents": sorted(self.revoked_agents),
                "revocation_dir_configured": self.revocation_dir is not None,
            }


class RunBudgetPlugin(GatewayPlugin):
    """Process-wide single-bucket USD hard budget controller for sandboxed sidecars.

    Unlike ``AgentBudgetPlugin``, ``RunBudgetPlugin`` completely ignores
    unauthenticated ``X-Avalon-Agent`` / ``X-Agent`` / ``X-Client-Name`` headers,
    enforces ``max_in_flight`` (default 1), clamps output ``max_tokens <= 4096``,
    pre-reserves worst-case USD before sending any upstream bytes (returning
    HTTP 402 when exhausted), and discards anomalous upstream ``usage`` reports
    (> 4x physical byte estimate) without tripping a global budget fuse.
    """

    name = "run_budget"
    DEFAULT_BUDGET_USD = 1.50
    DEFAULT_MAX_TOKENS_CAP = 4096

    def __init__(self, options=None):
        opts = options or {}
        if not isinstance(opts, dict):
            raise ValueError("run_budget options must be an object")

        raw_budget = opts.get("budget_usd", opts.get("run_budget_usd", self.DEFAULT_BUDGET_USD))
        if not isinstance(raw_budget, (int, float)) or isinstance(raw_budget, bool) or raw_budget <= 0:
            raise ValueError("run_budget budget_usd must be a positive number")
        self.budget_usd = float(raw_budget)

        max_in_flight = opts.get("max_in_flight", 1)
        if type(max_in_flight) is not int or max_in_flight < 1:
            raise ValueError("run_budget max_in_flight must be a positive integer")
        self.max_in_flight = max_in_flight

        max_tokens_cap = opts.get("max_tokens_cap", self.DEFAULT_MAX_TOKENS_CAP)
        if type(max_tokens_cap) is not int or not (1 <= max_tokens_cap <= self.DEFAULT_MAX_TOKENS_CAP):
            raise ValueError(f"run_budget max_tokens_cap must be an integer between 1 and {self.DEFAULT_MAX_TOKENS_CAP}")
        self.max_tokens_cap = max_tokens_cap

        in_rate = opts.get("input_cost_per_mtok", 3.0)
        out_rate = opts.get("output_cost_per_mtok", 15.0)
        if (
            not isinstance(in_rate, (int, float)) or isinstance(in_rate, bool) or in_rate < 0
            or not isinstance(out_rate, (int, float)) or isinstance(out_rate, bool) or out_rate < 0
        ):
            raise ValueError("run_budget cost rates must be non-negative numbers")
        self.input_cost_per_mtok = float(in_rate)
        self.output_cost_per_mtok = float(out_rate)

        cache_mult = opts.get("cache_creation_multiplier", 1.25)
        safety_mult = opts.get("safety_multiplier", 1.15)
        anomaly_factor = opts.get("anomaly_factor", 4.0)
        for label, val in (
            ("cache_creation_multiplier", cache_mult),
            ("safety_multiplier", safety_mult),
            ("anomaly_factor", anomaly_factor),
        ):
            if not isinstance(val, (int, float)) or isinstance(val, bool) or val < 1.0:
                raise ValueError(f"run_budget {label} must be >= 1.0")
        self.cache_creation_multiplier = float(cache_mult)
        self.safety_multiplier = float(safety_mult)
        self.anomaly_factor = float(anomaly_factor)

        tier_thresh = opts.get("tiered_pricing_threshold")
        if tier_thresh is not None and (type(tier_thresh) is not int or tier_thresh < 1):
            raise ValueError("run_budget tiered_pricing_threshold must be a positive integer")
        self.tiered_pricing_threshold = tier_thresh
        self.tiered_input_multiplier = float(opts.get("tiered_input_multiplier", 2.0))
        self.tiered_output_multiplier = float(opts.get("tiered_output_multiplier", 1.5))

        self._lock = threading.Lock()
        self._spent_usd = 0.0
        self._reserved_usd = 0.0
        self._in_flight = 0
        self._requests = 0
        self._rejected_402 = 0
        self._rejected_in_flight = 0
        self._anomalous_usage_count = 0

    def _effective_rates(self, ctx):
        meta = ctx.metadata if ctx is not None else {}
        t_in = meta.get("target_input_cost_per_mtok")
        t_out = meta.get("target_output_cost_per_mtok")
        t_cached = meta.get("target_cached_cost_per_mtok")
        in_rate = float(t_in) if isinstance(t_in, (int, float)) and not isinstance(t_in, bool) and t_in > 0 else self.input_cost_per_mtok
        out_rate = float(t_out) if isinstance(t_out, (int, float)) and not isinstance(t_out, bool) and t_out > 0 else self.output_cost_per_mtok
        cached_rate = float(t_cached) if isinstance(t_cached, (int, float)) and not isinstance(t_cached, bool) and t_cached >= 0 else None
        return in_rate, out_rate, cached_rate

    def _clamp_body_max_tokens(self, ctx, upstream_body):
        if not isinstance(upstream_body, dict):
            return upstream_body, self.max_tokens_cap
        body = copy.deepcopy(upstream_body)
        proto = (ctx.metadata.get("native_protocol") if ctx is not None else None) or (ctx.protocol if ctx is not None else "chat")
        cap = self.max_tokens_cap

        def _clamp_val(val):
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return min(val, cap)
            return cap

        if proto == "gemini":
            gen_key = "generationConfig" if "generationConfig" in body or "generation_config" not in body else "generation_config"
            gen = dict(body.get(gen_key) or {}) if isinstance(body.get(gen_key), dict) else {}
            tok_key = "maxOutputTokens" if "maxOutputTokens" in gen or "max_output_tokens" not in gen else "max_output_tokens"
            clamped = _clamp_val(gen.get(tok_key))
            gen[tok_key] = clamped
            body[gen_key] = gen
            return body, clamped
        if proto == "responses":
            clamped = _clamp_val(body.get("max_output_tokens"))
            body["max_output_tokens"] = clamped
            return body, clamped
        if "max_completion_tokens" in body:
            clamped = _clamp_val(body.get("max_completion_tokens"))
            body["max_completion_tokens"] = clamped
            if "max_tokens" in body:
                body["max_tokens"] = min(_clamp_val(body.get("max_tokens")), clamped)
            return body, clamped
        clamped = _clamp_val(body.get("max_tokens"))
        body["max_tokens"] = clamped
        return body, clamped

    def before_upstream(self, ctx, outgoing_headers, upstream_body):
        # Strictly process-wide: intentionally ignore X-Avalon-Agent / X-Agent / X-Client-Name.
        clamped_body, effective_max_tokens = self._clamp_body_max_tokens(ctx, upstream_body)
        raw_bytes = len(json.dumps(clamped_body, ensure_ascii=False).encode("utf-8"))
        est_in_tokens = max(raw_bytes // 2, 1)
        in_rate, out_rate, _ = self._effective_rates(ctx)
        worst_case = estimate_cost_usd(
            est_in_tokens,
            effective_max_tokens,
            cache_creation_tokens=est_in_tokens,
            cache_creation_multiplier=self.cache_creation_multiplier,
            input_cost_per_mtok=in_rate,
            output_cost_per_mtok=out_rate,
            tiered_pricing_threshold=self.tiered_pricing_threshold,
            tiered_input_multiplier=self.tiered_input_multiplier,
            tiered_output_multiplier=self.tiered_output_multiplier,
        )
        reserved_usd = round(worst_case * self.safety_multiplier, 8)

        with self._lock:
            # Release any stale reservation from an earlier attempt on the same ctx.
            if ctx is not None and ctx.metadata.get("_run_budget_in_flight"):
                stale_res = float(ctx.metadata.pop("_run_budget_reservation", 0.0) or 0.0)
                self._reserved_usd = max(0.0, self._reserved_usd - stale_res)
                self._in_flight = max(0, self._in_flight - 1)
                ctx.metadata["_run_budget_in_flight"] = False

            if self._in_flight >= self.max_in_flight:
                self._rejected_in_flight += 1
                raise PluginError(429, f"run_budget max_in_flight limit exceeded ({self.max_in_flight})")

            if self._spent_usd + self._reserved_usd + reserved_usd > self.budget_usd + 1e-9:
                self._rejected_402 += 1
                raise PluginError(
                    402,
                    f"run_budget exceeded: spent=${self._spent_usd:.4f}, "
                    f"reserved=${self._reserved_usd + reserved_usd:.4f}, limit=${self.budget_usd:.4f}",
                )

            self._in_flight += 1
            self._reserved_usd = round(self._reserved_usd + reserved_usd, 8)
            self._requests += 1

        if ctx is not None:
            ctx.metadata["_run_budget_in_flight"] = True
            ctx.metadata["_run_budget_settled"] = False
            ctx.metadata["_run_budget_reservation"] = reserved_usd
            ctx.metadata["_run_budget_req_bytes"] = raw_bytes
            ctx.metadata["_run_budget_est_in_tokens"] = est_in_tokens
            ctx.metadata["_run_budget_max_tokens"] = effective_max_tokens
            ctx.metadata["_run_budget_resp_bytes"] = 0

        return outgoing_headers, clamped_body

    def on_stream_event(self, ctx, chunk):
        if ctx is not None and isinstance(chunk, (bytes, bytearray)) and chunk:
            ctx.metadata["_run_budget_resp_bytes"] = int(ctx.metadata.get("_run_budget_resp_bytes", 0)) + len(chunk)
        return chunk

    @staticmethod
    def _extract_detailed_usage(result):
        if not isinstance(result, dict):
            return 0, 0, 0, 0, 0
        usage = result.get("usage")
        if isinstance(usage, dict):
            p_raw = usage.get("prompt_tokens")
            if p_raw is None:
                p_raw = usage.get("input_tokens")
            c_raw = usage.get("completion_tokens")
            if c_raw is None:
                c_raw = usage.get("output_tokens")
            cache_read = (
                usage.get("cached_tokens")
                or usage.get("cache_read_input_tokens")
                or (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
                or (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
                or 0
            )
            cache_create = usage.get("cache_creation_input_tokens") or 0
            if usage.get("input_tokens") is not None and usage.get("prompt_tokens") is None:
                # Anthropic reports input_tokens excluding cache_read/cache_create; keep total prompt consistent.
                if isinstance(p_raw, int) and not isinstance(p_raw, bool):
                    p_raw = p_raw + (int(cache_read) if isinstance(cache_read, int) and not isinstance(cache_read, bool) else 0) + (
                        int(cache_create) if isinstance(cache_create, int) and not isinstance(cache_create, bool) else 0
                    )
            thinking = (
                usage.get("thinking_tokens")
                or (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
                or (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
                or 0
            )
            return p_raw or 0, c_raw or 0, cache_read, cache_create, thinking
        meta = result.get("usageMetadata")
        if isinstance(meta, dict):
            return (
                meta.get("promptTokenCount") or 0,
                meta.get("candidatesTokenCount") or 0,
                meta.get("cachedContentTokenCount") or 0,
                0,
                meta.get("thoughtsTokenCount") or 0,
            )
        return 0, 0, 0, 0, 0

    def _settle(self, ctx, *, prompt_tokens, completion_tokens, cached_tokens=0, cache_creation_tokens=0, thinking_tokens=0, response_bytes=0):
        req_bytes = int(ctx.metadata.get("_run_budget_req_bytes", 0)) if ctx is not None else 0
        req_max_tokens = ctx.metadata.get("_run_budget_max_tokens", self.max_tokens_cap) if ctx is not None else self.max_tokens_cap
        clamped = clamp_reported_usage(
            prompt_tokens,
            completion_tokens,
            request_bytes=req_bytes,
            response_bytes=response_bytes,
            request_max_tokens=req_max_tokens,
            cached_tokens=cached_tokens,
            cache_creation_tokens=cache_creation_tokens,
            thinking_tokens=thinking_tokens,
            anomaly_factor=self.anomaly_factor,
        )
        in_rate, out_rate, cached_rate = self._effective_rates(ctx)
        actual_cost = estimate_cost_usd(
            clamped["prompt_tokens"],
            clamped["completion_tokens"],
            cached_tokens=clamped["cached_tokens"],
            cache_creation_tokens=clamped["cache_creation_tokens"],
            cache_creation_multiplier=self.cache_creation_multiplier,
            thinking_tokens=clamped["thinking_tokens"],
            input_cost_per_mtok=in_rate,
            output_cost_per_mtok=out_rate,
            cached_cost_per_mtok=cached_rate,
            tiered_pricing_threshold=self.tiered_pricing_threshold,
            tiered_input_multiplier=self.tiered_input_multiplier,
            tiered_output_multiplier=self.tiered_output_multiplier,
        )

        with self._lock:
            reservation = 0.0
            if ctx is not None:
                reservation = float(ctx.metadata.pop("_run_budget_reservation", 0.0) or 0.0)
                if ctx.metadata.get("_run_budget_in_flight"):
                    self._in_flight = max(0, self._in_flight - 1)
                    ctx.metadata["_run_budget_in_flight"] = False
                ctx.metadata["_run_budget_settled"] = True
            self._reserved_usd = max(0.0, round(self._reserved_usd - reservation, 8))
            if clamped["anomalous"]:
                # Discard forged upstream usage: never allow an anomalous report to blow the global fuse.
                self._anomalous_usage_count += 1
                if reservation > 0.0:
                    actual_cost = min(actual_cost, reservation)
                if ctx is not None:
                    ctx.metadata["anomalous_usage"] = True
                    ctx.metadata["anomalous_usage_reason"] = clamped["reason"]
                    ctx.metadata["clamped_usage"] = clamped
            self._spent_usd = round(self._spent_usd + actual_cost, 8)
        return clamped, actual_cost

    def after_response(self, ctx, result):
        if ctx is None:
            return result
        if isinstance(result, dict) and result.get("streamed") is True:
            # Streaming settlement happens in on_usage once StreamUsageTracker.finish() runs.
            return result
        if ctx.metadata.get("_run_budget_settled"):
            return result
        try:
            resp_bytes = len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError):
            resp_bytes = 0
        ctx.metadata["_run_budget_resp_bytes"] = resp_bytes
        p_tok, c_tok, cache_r, cache_c, think_tok = self._extract_detailed_usage(result)
        self._settle(
            ctx,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cached_tokens=cache_r,
            cache_creation_tokens=cache_c,
            thinking_tokens=think_tok,
            response_bytes=resp_bytes,
        )
        return result

    def on_usage(self, ctx, record):
        if ctx is None or not isinstance(record, dict):
            return
        if ctx.metadata.get("_run_budget_settled"):
            return
        if not ctx.metadata.get("_run_budget_in_flight") and "_run_budget_reservation" not in ctx.metadata:
            return
        resp_bytes = int(ctx.metadata.get("_run_budget_resp_bytes", 0))
        self._settle(
            ctx,
            prompt_tokens=record.get("prompt_tokens", 0),
            completion_tokens=record.get("completion_tokens", 0),
            cached_tokens=record.get("cached_tokens", 0),
            cache_creation_tokens=record.get("cache_creation_tokens", 0),
            thinking_tokens=record.get("thinking_tokens", 0),
            response_bytes=resp_bytes,
        )

    def on_error(self, ctx, status, reason):
        if ctx is None:
            return
        if ctx.metadata.get("_run_budget_settled"):
            return
        with self._lock:
            reservation = float(ctx.metadata.pop("_run_budget_reservation", 0.0) or 0.0)
            had_slot = bool(ctx.metadata.get("_run_budget_in_flight"))
            if had_slot:
                self._in_flight = max(0, self._in_flight - 1)
                ctx.metadata["_run_budget_in_flight"] = False
            self._reserved_usd = max(0.0, round(self._reserved_usd - reservation, 8))
            resp_bytes = int(ctx.metadata.get("_run_budget_resp_bytes", 0))
            req_bytes = int(ctx.metadata.get("_run_budget_req_bytes", 0))
            if had_slot and resp_bytes > 0:
                in_rate, out_rate, _ = self._effective_rates(ctx)
                partial_cost = estimate_partial_stream_cost_usd(
                    req_bytes,
                    resp_bytes,
                    input_cost_per_mtok=in_rate,
                    output_cost_per_mtok=out_rate,
                    tiered_pricing_threshold=self.tiered_pricing_threshold,
                    tiered_input_multiplier=self.tiered_input_multiplier,
                    tiered_output_multiplier=self.tiered_output_multiplier,
                )
                if reservation > 0.0:
                    partial_cost = min(partial_cost, reservation)
                self._spent_usd = round(self._spent_usd + partial_cost, 8)
                ctx.metadata["_run_budget_settled"] = True

    def status(self):
        with self._lock:
            return {
                "name": self.name,
                "budget_usd": self.budget_usd,
                "spent_usd": round(self._spent_usd, 6),
                "reserved_usd": round(self._reserved_usd, 6),
                "remaining_usd": round(max(0.0, self.budget_usd - self._spent_usd - self._reserved_usd), 6),
                "max_in_flight": self.max_in_flight,
                "in_flight": self._in_flight,
                "max_tokens_cap": self.max_tokens_cap,
                "requests": self._requests,
                "rejected_402": self._rejected_402,
                "rejected_in_flight": self._rejected_in_flight,
                "anomalous_usage_count": self._anomalous_usage_count,
            }



BUILTIN_PLUGINS = {
    "run_budget": RunBudgetPlugin,
    "model_rewrite": ModelRewritePlugin,
    "usage_metrics": UsageMetricsPlugin,
    "rate_limit": RateLimitPlugin,
    "privacy_guard": PrivacyGuardPlugin,
    "header_inject": HeaderInjectPlugin,
    "audit_log": AuditLogPlugin,
    "agent_budget": AgentBudgetPlugin,
}
PLUGIN_REGISTRY = BUILTIN_PLUGINS


def carry_over_plugin_budgets(plugins, previous, aliases):
    """Keep counters for matching active built-ins, never their old policies or request data.

    A local configuration may contain repeated instances. Pair them in execution
    order within each exact built-in type, independent of unrelated plugins.
    """
    cutoff = time.monotonic() - 60.0

    def recent(windows, keep=None):
        result = {}
        for key, timestamps in windows.items():
            if keep is not None and key not in keep:
                continue
            current = deque(ts for ts in timestamps if ts > cutoff)
            if current:
                result[key] = current
        return result

    for kind in (RateLimitPlugin, AgentBudgetPlugin):
        old_instances = (plugin for plugin in previous if type(plugin) is kind)
        new_instances = (plugin for plugin in plugins if type(plugin) is kind)
        for old, new in zip(old_instances, new_instances):
            with old._lock:
                if kind is RateLimitPlugin:
                    new._windows = recent(old._windows, aliases)
                else:
                    new._windows = recent(old._windows)
                    new._key_windows = recent(old._key_windows)
                    new._day = new._utc_day()
                    if old._day == new._day:
                        new._daily_tokens = dict(old._daily_tokens)
                        new._key_daily_tokens = dict(old._key_daily_tokens)


def load_external_plugin(plugin_dir, module_name, options):
    if not plugin_dir:
        raise ValueError("external plugins require an explicit plugin_dir in gateway configuration")
    base = Path(plugin_dir).resolve(strict=True)
    if "/" in module_name or "\\" in module_name or ".." in module_name or not module_name.isidentifier():
        raise ValueError("invalid external plugin module name")
    target = (base / f"{module_name}.py").resolve(strict=True)
    if not target.is_relative_to(base) or not target.is_file():
        raise ValueError("external plugin must live inside the configured plugin_dir")
    spec = importlib.util.spec_from_file_location(f"avalon_gw_plugin_{module_name}", target)
    if spec is None or spec.loader is None:
        raise ValueError("could not load external plugin module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    factory = getattr(module, "create_plugin", None)
    if not callable(factory):
        raise ValueError("external plugin module must define create_plugin(options)")
    plugin = factory(options)
    if not isinstance(plugin, GatewayPlugin):
        raise ValueError("create_plugin must return a GatewayPlugin instance")
    return plugin


def load_plugins(specs, *, plugin_dir=None, state_dir=None, allow_external=True):
    if specs is None:
        return []
    if not isinstance(specs, list):
        raise ValueError("plugins must be a list of plugin configurations")
    loaded = []
    try:
        _load_plugins_into(loaded, specs, plugin_dir, state_dir, allow_external)
    except Exception:
        close_plugins(loaded)
        raise
    return loaded


def close_plugins(plugins):
    for plugin in plugins:
        try:
            close = getattr(plugin, "close", None)
            if callable(close):
                close()
        except Exception:
            pass


def _load_plugins_into(loaded, specs, plugin_dir, state_dir, allow_external):
    for spec in specs:
        if isinstance(spec, str):
            ptype, options = spec, {}
        elif isinstance(spec, dict) and isinstance(spec.get("type"), str):
            ptype = spec["type"]
            options = {k: v for k, v in spec.items() if k not in {"type", "enabled"}}
            if spec.get("enabled") is False:
                continue
        else:
            raise ValueError("each plugin entry must be a name string or object with 'type'")
        if ptype == "external":
            if not allow_external:
                raise ValueError("external plugins are disabled (--disable-external-plugins)")
            mod = options.get("module")
            if not isinstance(mod, str):
                raise ValueError("external plugin requires a 'module' string")
            loaded.append(load_external_plugin(plugin_dir, mod, options.get("options", {})))
        elif ptype == "privacy_guard":
            loaded.append(PrivacyGuardPlugin(options, state_dir=state_dir, _from_config=True))
        elif ptype == "audit_log":
            loaded.append(AuditLogPlugin(options, state_dir=state_dir))
        elif ptype in BUILTIN_PLUGINS:
            loaded.append(BUILTIN_PLUGINS[ptype](options))
        else:
            raise ValueError(f"unknown model gateway plugin: {ptype}")
