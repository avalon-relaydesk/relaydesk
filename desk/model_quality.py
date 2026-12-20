"""Request-local quality observations. No prompts, header values or provider text in receipts."""
from collections import Counter
import hashlib
import json
import os
import re

from .public_text import PRIVATE_MATERIAL

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}")
_SECRET = re.compile(r"(?i)^(?:av[mk]_|sk[-_]|gh[pousr]_|AIza|eyJ|Bearer|https?:|npm_)")
_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "adaptive", "enabled", "disabled")
_CONTROL_HEADERS = ("anthropic-version", "anthropic-beta", "openai-beta")
_TRANSPORT_HEADERS = ("user-agent", "via", "forwarded", "x-forwarded-for", "x-real-ip", "cf-connecting-ip")
_HEADERS = _CONTROL_HEADERS + _TRANSPORT_HEADERS
_CONTEXT = ("messages", "input", "system", "instructions", "contents", "systemInstruction",
            "system_instruction", "tools", "functions")
_NODE_BOUND = ("previous_response_id", "conversation", "cachedContent", "cached_content",
               "reasoning_history", "container", "item_reference")
_CONTROLS = ("reasoning_effort", "reasoning", "thinking", "output_config", "context_management",
             "previous_response_id", "conversation", "truncation", "cachedContent", "cached_content",
             "tool_choice", "toolConfig", "tool_config", "parallel_tool_calls", "response_format",
             "service_tier", "max_tool_calls", "include", "container", "betas", "mcp_servers",
             "reasoning_budget", "thinking_budget", "enable_thinking", "chat_template_kwargs")
_FLAGS = ("thoughtSignature", "thought_signature", "signature", "thinking_signature",
          "reasoning_opaque", "encrypted_content", "reasoning_content")
_FINISH = ("stop", "end_turn", "length", "max_tokens", "tool_calls", "tool_use", "stop_sequence",
           "content_filter", "refusal", "pause_turn", "STOP", "MAX_TOKENS", "SAFETY", "completed",
           "incomplete", "failed", "max_output_tokens", "function_call", "MALFORMED_FUNCTION_CALL")


def _obj(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    if isinstance(value, list):
        return (item for item in value if isinstance(item, dict))
    return iter(())


def _safe_model(value, secrets):
    if (isinstance(value, str) and _MODEL.fullmatch(value) and not _SECRET.match(value)
            and not PRIVATE_MATERIAL.search(value) and "://" not in value
            and not any(secret and secret in value for secret in secrets)):
        return value
    return ""


def header(headers, key):
    """Preserve list-valued beta headers across repeated, case-insensitive HTTP field lines."""
    if hasattr(headers, "get_all"):
        values = headers.get_all(key) or []
    else:
        values = [v for k, v in headers.items() if k.lower() == key.lower() and isinstance(v, str)]
    if not values:
        return ""
    return ", ".join(values) if key.lower() in ("anthropic-beta", "openai-beta") else values[0]


def _effort(obj):
    gen = _obj(obj.get("generationConfig") or obj.get("generation_config"))
    cfg = _obj(gen.get("thinkingConfig") or gen.get("thinking_config"))
    thinking = _obj(obj.get("thinking"))
    level = (obj.get("reasoning_effort") or _obj(obj.get("reasoning")).get("effort")
             or _obj(obj.get("output_config")).get("effort") or thinking.get("type")
             or cfg.get("thinkingLevel") or cfg.get("thinking_level"))
    budget = thinking.get("budget_tokens", cfg.get("thinkingBudget", cfg.get("thinking_budget")))
    out = {}
    if isinstance(level, str):
        out["effort"] = level.lower() if level.lower() in _LEVELS else "other"
    if type(budget) is int and -1 <= budget < 2**31:
        out["budget"] = budget
    return out


def _snapshot(body, headers):
    # The snapshot lives for one request only. No raw context or tool arguments are copied.
    gen = _obj(body.get("generationConfig") or body.get("generation_config"))
    controls = {key: body[key] for key in _CONTROLS if body.get(key) is not None}
    for key in ("thinkingConfig", "thinking_config", "responseSchema", "responseMimeType"):
        if gen.get(key) is not None:
            controls[key] = gen[key]
    for obj, fields in ((body, ("max_completion_tokens", "max_tokens", "max_output_tokens")),
                        (gen, ("maxOutputTokens", "max_output_tokens"))):
        for key in fields:
            if obj.get(key) is not None:
                controls["output_limit"] = obj[key]
    if _obj(body.get("text")).get("format") is not None:
        controls["text.format"] = body["text"]["format"]
    for name in _HEADERS:
        value = header(headers, name)
        if value:
            controls[name] = value
    counts = Counter()
    if body.get("tools"):
        counts["tools"] = len(body["tools"]) if isinstance(body["tools"], list) else 1
    for collection in ("input", "messages", "contents"):
        messages = body.get(collection)
        if isinstance(messages, list) and len(messages) > 1:
            # Moving system instructions to a protocol's top-level field is lossless.
            turns = sum(1 for m in _items(messages) if m.get("role") not in ("system", "developer"))
            if turns > 1:
                counts["context_items"] += turns
        for msg in _items(messages):
            if msg.get("type") == "item_reference":
                counts["item_reference"] += 1
            if msg.get("role") == "developer":
                counts["developer_role"] += 1
            for name in _FLAGS:
                if msg.get(name):
                    counts["reasoning_history"] += 1
            if msg.get("type") == "reasoning" or msg.get("reasoning"):
                counts["reasoning_history"] += 1
            if msg.get("type") in ("function_call", "function_call_output") or msg.get("role") == "tool":
                counts["tool_history"] += 1
            if msg.get("function_call"):
                counts["tool_history"] += 1
            counts["tool_history"] += sum(1 for _ in _items(msg.get("tool_calls")))
            for part in _items(msg.get("content") or msg.get("parts")):
                if part.get("type") in ("image_url", "image", "input_image", "input_file", "document", "input_audio") or any(
                    k in part for k in ("inlineData", "inline_data", "fileData", "file_data")
                ):
                    counts["media"] += 1
                if part.get("type") in ("thinking", "redacted_thinking") or part.get("thought"):
                    counts["reasoning_history"] += 1
                if any(part.get(k) for k in _FLAGS):
                    counts["reasoning_history"] += 1
                if part.get("type") in ("tool_use", "tool_result") or any(
                    k in part for k in ("functionCall", "function_call", "functionResponse", "function_response")
                ):
                    counts["tool_history"] += 1
    controls.update({k: n for k, n in counts.items() if n})
    # Compare values in memory even if a middleware mutates an object in place.
    return {key: json.dumps(val, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
            for key, val in controls.items()}


def _loss(before, after):
    return sorted(k for k, v in before.items() if after.get(k) != v and k not in _TRANSPORT_HEADERS)


def _context_digest(body):
    # In-memory only. Compare the post-privacy context to the final native request, even
    # when a later hook mutates a nested tool argument or removes a single message.
    return {key: hashlib.sha256(json.dumps(body[key], sort_keys=True, ensure_ascii=False,
                                          separators=(",", ":")).encode("utf-8", "replace")).digest()
            for key in _CONTEXT if key in body}


def network_path(req, local=False):
    """Observe urllib's selected proxy after open. Never contact an IP lookup service."""
    if local:
        return "local"
    if req.has_proxy() or getattr(req, "_tunnel_host", None):
        return "environment_proxy" if os.getenv("https_proxy") or os.getenv("HTTPS_PROXY") else "system_proxy"
    return "direct"


class Observation:
    """One HTTP exchange, independent of mutable plugin context and of client-visible aliases."""

    def __init__(self, body, headers, protocol, secrets=(), *, query=""):
        self.secrets = secrets
        self.incoming = _snapshot(body, headers)
        self.routed = self.masked = self.incoming
        self.beta_query = protocol in ("messages", "count") and query == "beta=true"
        self.strict = False
        self.context = {}
        self.data = {"client": protocol, "requested": _safe_model(body.get("model"), secrets),
                     "input": _effort(body), "stream": body.get("stream") is True, "attempts": [],
                     "protected": False, "loss": [], "header_changes": {}, "stripped": []}

    def protect(self, strict):
        self.strict = bool(strict)
        self.data["protected"] = self.strict

    def _native_fields(self):
        # Generic output limits can be translated exactly. Prefer native for structured history.
        fields = (self.incoming.keys() | self.routed.keys()) - set(_TRANSPORT_HEADERS) - {"output_limit"}
        if self.beta_query:
            fields.add("beta_query")
        if self.data["client"] == "count":
            fields.add("token_count")
        return fields

    def native_required(self):
        return self.strict and bool(self._native_fields())

    def block_native(self):
        self.data.update(blocked=True, loss=["native_protocol", *sorted(self._native_fields())])

    def unsupported(self, reason):
        # Publish only predeclared controls, never arbitrary provider text or input field names.
        fields = self._native_fields()
        found = [k for k in fields if k in reason]
        if found:
            self.data.update(blocked=True, loss=sorted(found))

    def block_nonportable_retry(self):
        fields = sorted(set(_NODE_BOUND).intersection(self.incoming.keys() | self.masked.keys()))
        if self.strict and fields:
            self.data.update(blocked=True, loss=["node_bound_context", *fields])
            return True
        return False

    def before_route(self, body):
        # Capture before hooks can rewrite an alias to a protected route.
        self.context = _context_digest(body)

    def check_route(self, body, headers):
        self.routed = _snapshot(body, headers)
        changes = set(_loss(self.incoming, self.routed))
        if self.strict:
            changes.update(_loss(self.context, _context_digest(body)))
        self.data["route_loss"] = sorted(changes)

    def after_mask(self, body, headers, mode):
        self.masked = _snapshot(body, headers) if mode != "off" else self.routed
        if self.strict:
            self.context = _context_digest(body)
        self.data["privacy"] = mode
        self.data["after_mask"] = _effort(body)
        self.data["mask_loss"] = _loss(self.routed, self.masked)
        self.data["loss"] = sorted(set(self.data["mask_loss"]) | set(self.data.get("route_loss", [])))

    def prepare(self, target, native):
        self.data.update(native=native, target=_safe_model(target.model, self.secrets),
                         translated=self.data["client"] not in (native, "count"), stripped=[])

    def outgoing(self, body, headers, stripped):
        final = _snapshot(body, headers)
        changes = {}
        for k in _HEADERS:
            if k in self.incoming or k in final:
                changes[k] = ("added" if k not in self.incoming else "removed" if k not in final
                              else "preserved" if final[k] == self.incoming[k] else "changed")
        loss = set(self.data.get("mask_loss", [])) | set(_loss(self.masked, final))
        loss.update(self.data.get("route_loss", []))
        if self.strict and not self.data["translated"]:
            loss.update(_loss(self.context, _context_digest(body)))
        if self.data.get("native") != "gemini" and _safe_model(body.get("model"), self.secrets) != self.data["target"]:
            loss.add("model")
        self.data.update(output=_effort(body), header_changes=changes, loss=sorted(loss),
                         stripped=list(dict.fromkeys(stripped)))

    def sent(self, idx):
        self.data["attempts"].append({"index": idx, "target": self.data["target"],
                                      "native": self.data["native"], "loss": self.data["loss"]})

    def observe(self, obj):
        """Called once for JSON or once per decoded native SSE frame, before translation."""
        obj = _obj(obj)
        kind = obj.get("type")
        raw = (_obj(obj.get("response")) if isinstance(kind, str) and kind.startswith("response.")
               else _obj(obj.get("message")) if kind == "message_start" else obj)
        model = _safe_model(raw.get("model") or raw.get("modelVersion"), self.secrets)
        if model:
            if self.data.get("reported") not in (None, model):
                self.data["inconsistent"] = True
            self.data["reported"] = model
        fingerprint = raw.get("system_fingerprint")
        if isinstance(fingerprint, str) and 0 < len(fingerprint) <= 160:
            self.data["backend"] = hashlib.sha256(fingerprint.encode("utf-8", "replace")).hexdigest()[:16]
        usage = _obj(raw.get("usage"))
        for n in (_obj(usage.get("completion_tokens_details")).get("reasoning_tokens"),
                  _obj(usage.get("output_tokens_details")).get("reasoning_tokens"),
                  _obj(raw.get("usageMetadata")).get("thoughtsTokenCount"), usage.get("thinking_tokens")):
            if type(n) is int and 0 <= n < 2**40:
                self.data["reasoning_tokens"] = n
        choice = next(_items(raw.get("choices")), {})
        cand = next(_items(raw.get("candidates")), {})
        end = (raw.get("stop_reason") or _obj(raw.get("delta")).get("stop_reason")
               or choice.get("finish_reason") or cand.get("finishReason")
               or _obj(raw.get("incomplete_details")).get("reason") or raw.get("status"))
        if end in _FINISH:
            self.data["finish"] = end
        if (end in ("tool_calls", "tool_use", "function_call")
                or _obj(obj.get("content_block")).get("type") == "tool_use"
                or _obj(obj.get("item")).get("type") == "function_call"
                or any(item.get("type") == "function_call" for item in _items(raw.get("output")))
                or any("functionCall" in p for p in _items(_obj(cand.get("content")).get("parts")))
                or _obj(choice.get("delta") or choice.get("message")).get("tool_calls")):
            self.data["tool_call"] = True
        if _effort(raw):
            self.data["reported_settings"] = _effort(raw)

    def receipt(self, status):
        data = self.data
        issues = []
        if data["loss"]:
            issues.append("blocked" if data.get("blocked") else "parameter_loss")
        if data.get("inconsistent") or (data.get("reported") and data.get("target")
                                       and data["reported"] != data["target"]):
            issues.append("model_difference")
        if any(data.get("output", {}).get(k) not in (None, v) for k, v in data.get("reported_settings", {}).items()):
            issues.append("effort_difference")
        if len(data["attempts"]) > 1:
            issues.append("failover")
        if data.get("finish") in ("length", "max_tokens", "MAX_TOKENS", "incomplete", "max_output_tokens"):
            issues.append("incomplete")
        if status == 200 and data.get("stream_complete") is False:
            issues.append("missing_terminal")
        data["issues"] = issues
        data["state"] = ("blocked" if data.get("blocked") else "failed" if status != 200 else
                         "warning" if issues else "observed" if data.get("reported") and data.get("target") else "unknown")
        return data
