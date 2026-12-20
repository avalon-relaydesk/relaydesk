"""Multi-strategy routing engine for the Avalon local BYOK model gateway.

Supports:
- Routing strategies: order, rotate, weight, least_used, fastest (EWMA TTFT/TPS),
  cheapest, fit (context window), drain (quota-aware), smart (composite)
- Session affinity (stays): auto, session, turn, off, strict
- Header-aware Retry-After / rate-limit reset cooldowns + manual unrest
- Conditional routing rules: min/max tokens, has_images, agent header,
  compacting detection, time window / pause
- Auto-synthesized auto/<model> pools when multiple routes expose the same model
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import fnmatch
import hashlib
import json
import random
import re
import threading
import time

from .model_usage import extract_agent_name


DEFAULT_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_UPSTREAM_COOLDOWN_SECONDS = 900.0
STRATEGIES = frozenset({
    "order", "rotate", "weight", "least_used", "fastest", "cheapest", "fit", "drain", "smart",
})
STAYS_MODES = frozenset({"auto", "session", "turn", "off", "strict"})

_DURATION_RE = re.compile(
    r"^\s*(?:(?P<h>\d+(?:\.\d+)?)h)?(?:(?P<m>\d+(?:\.\d+)?)m(?!s))?(?:(?P<s>\d+(?:\.\d+)?)s)?(?:(?P<ms>\d+(?:\.\d+)?)ms)?\s*$",
    re.IGNORECASE,
)
_HHMM_RE = re.compile(r"^(?P<hh>\d{1,2}):(?P<mm>\d{2})$")
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_COMPACT_MARKERS = (
    "compact the conversation",
    "compact this conversation",
    "conversation compaction",
    "summarize the conversation so far",
    "summary of the conversation so far",
    "create a concise summary of the conversation",
    "hand off this conversation",
    "<compact>",
    "[compacting]",
)
_VENDOR_PREFIXES = frozenset({
    "openai", "anthropic", "google", "gemini", "deepseek", "xai", "meta",
    "mistral", "qwen", "cohere", "bedrock", "vertex", "azure", "openrouter",
})


class RoutePausedError(Exception):
    """Raised when a route or conditional rule explicitly pauses traffic."""


@dataclass(frozen=True)
class UpstreamTarget:
    name: str
    model: str
    base: str
    key: str | None
    protocols: tuple[str, ...]
    limit: int | None = None
    weight: float = 1.0
    context_window: int | None = None
    input_cost_per_mtok: float | None = None
    output_cost_per_mtok: float | None = None
    cached_cost_per_mtok: float | None = None
    draining: bool = False
    quota_limit: int | None = None
    quota_reset_at: float | None = None
    provider: str = ""


@dataclass
class RoutePool:
    alias: str
    upstreams: tuple[UpstreamTarget, ...]
    cooldown_seconds: float = 60.0
    retry_statuses: frozenset[int] = DEFAULT_RETRY_STATUSES
    strategy: str = "order"
    stays: str = "auto"
    rules: tuple[dict, ...] = ()
    paused: bool = False
    auto_synthesized: bool = False
    quality_guard: str = "observe"


@dataclass
class _UpstreamStats:
    active: int = 0
    total_requests: int = 0
    quota_used: int = 0
    errors: int = 0
    ewma_ttft_ms: float | None = None
    ewma_tps: float | None = None
    ewma_latency_ms: float | None = None
    samples: int = 0


def canonical_model_id(model):
    """Return canonical model name by stripping known single vendor namespace prefixes."""
    if not isinstance(model, str):
        return ""
    cleaned = model.strip()
    if "/" in cleaned:
        prefix, rest = cleaned.split("/", 1)
        if rest and prefix.lower() in _VENDOR_PREFIXES:
            return rest
    return cleaned


def parse_iso_timestamp(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid timestamp value")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_single_retry_value(raw, now_wall):
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    # Numeric seconds or Unix epoch timestamp.
    try:
        num = float(text)
    except ValueError:
        num = None
    if num is not None:
        if num > 1_000_000_000:
            return max(0.0, num - now_wall.timestamp())
        return max(0.0, num)
    # Duration notation like "45s", "2m30s", "500ms", "1h5m".
    match = _DURATION_RE.match(text)
    if match and any(match.group(k) is not None for k in ("h", "m", "s", "ms")):
        total = 0.0
        if match.group("h"):
            total += float(match.group("h")) * 3600.0
        if match.group("m"):
            total += float(match.group("m")) * 60.0
        if match.group("s"):
            total += float(match.group("s"))
        if match.group("ms"):
            total += float(match.group("ms")) / 1000.0
        return max(0.0, total)
    # ISO-8601 datetime string.
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - now_wall).total_seconds())
    except ValueError:
        pass
    # RFC 7231 HTTP-date.
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, (dt - now_wall).total_seconds())
    except (TypeError, ValueError):
        pass
    return None


def parse_retry_after(headers, default_cooldown=60.0, *, now_wall=None):
    """Extract cooldown delay in seconds from Retry-After or rate-limit reset headers."""
    if not headers:
        return float(default_cooldown)
    wall = now_wall or datetime.now(timezone.utc)
    if wall.tzinfo is None:
        wall = wall.replace(tzinfo=timezone.utc)
    if hasattr(headers, "items"):
        lowered = {str(k).lower(): str(v) for k, v in headers.items() if v is not None}
    else:
        lowered = {}

    if "retry-after-ms" in lowered:
        try:
            ms_val = float(lowered["retry-after-ms"].strip())
            if ms_val > 0:
                return min(ms_val / 1000.0, MAX_UPSTREAM_COOLDOWN_SECONDS)
        except ValueError:
            pass

    candidates = []
    for key in (
        "retry-after",
        "anthropic-ratelimit-requests-reset",
        "anthropic-ratelimit-tokens-reset",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
        "x-ratelimit-reset",
    ):
        if key in lowered:
            parsed = _parse_single_retry_value(lowered[key], wall)
            if parsed is not None and parsed > 0:
                candidates.append(min(parsed, MAX_UPSTREAM_COOLDOWN_SECONDS))
    if candidates:
        return min(max(candidates), MAX_UPSTREAM_COOLDOWN_SECONDS)
    return min(max(0.0, float(default_cooldown)), MAX_UPSTREAM_COOLDOWN_SECONDS)


def _iter_text_and_images(value):
    """Yield (text_chunk, is_image) pairs across OpenAI, Anthropic, Responses, and Gemini payloads."""
    if isinstance(value, str):
        yield value, False
        return
    if isinstance(value, list):
        for item in value:
            yield from _iter_text_and_images(item)
        return
    if isinstance(value, dict):
        kind = value.get("type")
        if kind in {"image_url", "input_image", "image"}:
            yield "", True
            return
        if any(k in value for k in ("inlineData", "inline_data", "fileData", "file_data")):
            blob = value.get("inlineData") or value.get("inline_data") or value.get("fileData") or value.get("file_data")
            if isinstance(blob, dict):
                mime = str(blob.get("mimeType") or blob.get("mime_type") or "")
                if not mime or mime.startswith("image/"):
                    yield "", True
                    return
        for k in ("text", "content", "input", "system", "instructions", "thinking", "arguments", "output"):
            if k in value and value[k] is not None:
                yield from _iter_text_and_images(value[k])
        for k in ("messages", "contents", "parts", "systemInstruction", "system_instruction"):
            if k in value and value[k] is not None:
                yield from _iter_text_and_images(value[k])


def estimate_request_tokens(payload):
    """Rough fast token estimate (~4 chars/token) plus requested output budget."""
    if not isinstance(payload, dict):
        return 0
    chars = 0
    image_count = 0
    for text, is_img in _iter_text_and_images(payload):
        if is_img:
            image_count += 1
        else:
            chars += len(text)
    if "tools" in payload and isinstance(payload["tools"], list):
        try:
            chars += len(json.dumps(payload["tools"], ensure_ascii=False))
        except (TypeError, ValueError):
            pass
    est = max(1, (chars + 3) // 4) if chars else 0
    est += image_count * 768
    out_budget = (
        payload.get("max_completion_tokens")
        or payload.get("max_output_tokens")
        or payload.get("max_tokens")
        or ((payload.get("generationConfig") or payload.get("generation_config") or {}).get("maxOutputTokens")
            if isinstance(payload.get("generationConfig") or payload.get("generation_config"), dict) else 0)
        or 0
    )
    if isinstance(out_budget, int) and out_budget > 0:
        est += out_budget
    return est


def payload_has_images(payload):
    if not isinstance(payload, dict):
        return False
    return any(is_img for _, is_img in _iter_text_and_images(payload))


def is_compacting_request(payload, headers=None):
    if headers:
        lowered = {str(k).lower(): str(v).strip().lower() for k, v in headers.items() if v is not None}
        if lowered.get("x-avalon-compacting") in {"1", "true", "yes"}:
            return True
    if not isinstance(payload, dict):
        return False
    if payload.get("metadata") and isinstance(payload["metadata"], dict):
        if payload["metadata"].get("compacting") is True:
            return True
    sample_chunks = []
    for text, is_img in _iter_text_and_images(payload):
        if not is_img and text:
            sample_chunks.append(text.lower())
            if sum(len(c) for c in sample_chunks) > 4096:
                break
    joined = "\n".join(sample_chunks)
    return any(marker in joined for marker in _COMPACT_MARKERS)


def _is_tool_continuation(payload):
    if not isinstance(payload, dict):
        return False
    msgs = payload.get("messages")
    if isinstance(msgs, list) and msgs:
        last = msgs[-1]
        if isinstance(last, dict):
            if last.get("role") == "tool":
                return True
            content = last.get("content")
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                return True
    inp = payload.get("input")
    if isinstance(inp, list) and inp:
        last = inp[-1]
        if isinstance(last, dict) and last.get("type") == "function_call_output":
            return True
    contents = payload.get("contents")
    if isinstance(contents, list) and contents:
        last = contents[-1]
        if isinstance(last, dict):
            parts = last.get("parts") or []
            if isinstance(parts, list) and any(
                isinstance(p, dict) and ("functionResponse" in p or "function_response" in p) for p in parts
            ):
                return True
    return False


def derive_session_key(payload, headers=None, *, explicit_only=False):
    """Derive a stable session identifier from headers or conversation prefix."""
    if headers:
        lowered = {str(k).lower(): str(v).strip() for k, v in headers.items() if v is not None}
        for key in ("x-avalon-session", "x-session-id", "x-conversation-id"):
            if lowered.get(key):
                return "hdr:" + lowered[key][:128]
    if isinstance(payload, dict):
        if isinstance(payload.get("previous_response_id"), str) and payload["previous_response_id"].strip():
            return "prev:" + payload["previous_response_id"].strip()[:128]
        meta = payload.get("metadata")
        if isinstance(meta, dict) and isinstance(meta.get("session_id"), str) and meta["session_id"].strip():
            return "meta:" + meta["session_id"].strip()[:128]
    if explicit_only:
        return ""
    if not isinstance(payload, dict):
        return ""
    # Derive deterministic conversation prefix fingerprint (system + first user message).
    fingerprint_parts = []
    if "system" in payload and payload["system"]:
        fingerprint_parts.append("sys:" + json.dumps(payload["system"], sort_keys=True, ensure_ascii=False)[:512])
    if "instructions" in payload and payload["instructions"]:
        fingerprint_parts.append("ins:" + str(payload["instructions"])[:512])
    msgs = payload.get("messages")
    if isinstance(msgs, list) and msgs:
        for msg in msgs[:3]:
            if isinstance(msg, dict) and msg.get("role") in {"system", "user"}:
                fingerprint_parts.append(json.dumps(msg, sort_keys=True, ensure_ascii=False)[:512])
                if msg.get("role") == "user":
                    break
    elif "input" in payload:
        inp = payload["input"]
        first = inp[0] if isinstance(inp, list) and inp else inp
        fingerprint_parts.append(json.dumps(first, sort_keys=True, ensure_ascii=False)[:512])
    elif isinstance(payload.get("contents"), list) and payload["contents"]:
        fingerprint_parts.append(json.dumps(payload["contents"][0], sort_keys=True, ensure_ascii=False)[:512])
    if not fingerprint_parts:
        return ""
    digest = hashlib.sha256("\n".join(fingerprint_parts).encode("utf-8")).hexdigest()[:16]
    return "conv:" + digest


def derive_turn_key(payload, headers=None):
    if headers:
        lowered = {str(k).lower(): str(v).strip() for k, v in headers.items() if v is not None}
        if lowered.get("x-avalon-turn"):
            return "turn:" + lowered["x-avalon-turn"][:128]
    session = derive_session_key(payload, headers, explicit_only=False)
    if not session:
        return ""
    # Count user text turns (excluding pure tool_result continuations) so tool loop stays in one turn.
    turn_num = 0
    if isinstance(payload, dict):
        msgs = payload.get("messages")
        if isinstance(msgs, list):
            for msg in msgs:
                if not isinstance(msg, dict):
                    continue
                if msg.get("role") == "user":
                    content = msg.get("content")
                    is_tool_res = isinstance(content, list) and content and all(
                        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
                    )
                    if not is_tool_res:
                        turn_num += 1
        elif isinstance(payload.get("contents"), list):
            for entry in payload["contents"]:
                if isinstance(entry, dict) and entry.get("role", "user") == "user":
                    parts = entry.get("parts") or []
                    is_fn_resp = isinstance(parts, list) and parts and all(
                        isinstance(p, dict) and ("functionResponse" in p or "function_response" in p) for p in parts
                    )
                    if not is_fn_resp:
                        turn_num += 1
        elif isinstance(payload.get("input"), list):
            for entry in payload["input"]:
                if isinstance(entry, dict) and entry.get("role") == "user":
                    turn_num += 1
        else:
            turn_num = 1
    return f"{session}#t{turn_num}"


def _parse_hhmm(raw):
    if not isinstance(raw, str):
        raise ValueError("time_window start/end must be HH:MM strings")
    match = _HHMM_RE.match(raw.strip())
    if not match:
        raise ValueError(f"invalid HH:MM time_window value: {raw}")
    hh, mm = int(match.group("hh")), int(match.group("mm"))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"out-of-range HH:MM time_window value: {raw}")
    return hh * 60 + mm


def _matches_time_window(spec, now_wall):
    if not isinstance(spec, dict):
        return False
    tz_offset = spec.get("tz_offset_hours", 0)
    local_dt = now_wall.astimezone(timezone(timedelta(hours=float(tz_offset))))
    days = spec.get("days")
    if days:
        allowed_days = {str(d).strip().lower()[:3] for d in days}
        if _WEEKDAYS[local_dt.weekday()] not in allowed_days:
            return False
    start_m = _parse_hhmm(spec.get("start", "00:00"))
    end_m = _parse_hhmm(spec.get("end", "23:59"))
    cur_m = local_dt.hour * 60 + local_dt.minute
    if start_m <= end_m:
        return start_m <= cur_m <= end_m
    # Overnight window (e.g., 22:00 to 06:00).
    return cur_m >= start_m or cur_m <= end_m


def validate_routing_rule(rule):
    if not isinstance(rule, dict):
        raise ValueError("routing rule must be an object")
    allowed = {
        "name", "when", "alias", "model", "min_tokens", "max_tokens", "has_images",
        "agent", "compacting", "time_window", "paused", "to", "prefer_upstream", "action",
    }
    if rule.keys() - allowed:
        raise ValueError("unknown field in routing rule: " + ", ".join(sorted(rule.keys() - allowed)))
    cond = dict(rule.get("when") or {})
    if "when" in rule and not isinstance(rule["when"], dict):
        raise ValueError("routing rule 'when' must be an object")
    for k in ("alias", "model", "min_tokens", "max_tokens", "has_images", "agent", "compacting", "time_window", "paused"):
        if k in rule and k not in cond:
            cond[k] = rule[k]
    allowed_cond = {"alias", "model", "min_tokens", "max_tokens", "has_images", "agent", "compacting", "time_window", "paused"}
    if cond.keys() - allowed_cond:
        raise ValueError("unknown condition in routing rule")
    if "min_tokens" in cond and (type(cond["min_tokens"]) is not int or cond["min_tokens"] < 0):
        raise ValueError("min_tokens must be a non-negative integer")
    if "max_tokens" in cond and (type(cond["max_tokens"]) is not int or cond["max_tokens"] < 0):
        raise ValueError("max_tokens must be a non-negative integer")
    if "has_images" in cond and not isinstance(cond["has_images"], bool):
        raise ValueError("has_images must be a boolean")
    if "compacting" in cond and not isinstance(cond["compacting"], bool):
        raise ValueError("compacting must be a boolean")
    if "paused" in cond and not isinstance(cond["paused"], bool):
        raise ValueError("paused must be a boolean")
    if "time_window" in cond:
        tw = cond["time_window"]
        if not isinstance(tw, dict):
            raise ValueError("time_window must be an object")
        _parse_hhmm(tw.get("start", "00:00"))
        _parse_hhmm(tw.get("end", "23:59"))
    action = rule.get("action", "route")
    if action not in {"route", "pause"}:
        raise ValueError("routing rule action must be 'route' or 'pause'")
    if action == "route" and not rule.get("to") and not rule.get("prefer_upstream") and not cond.get("paused"):
        raise ValueError("routing rule requires 'to', 'prefer_upstream', or pause action")
    return {
        "name": str(rule.get("name") or ""),
        "when": cond,
        "to": rule.get("to"),
        "prefer_upstream": rule.get("prefer_upstream"),
        "action": action,
    }


def _rule_matches(rule, alias, payload, headers, now_wall, *, agent=None):
    cond = rule["when"]
    if "alias" in cond and not fnmatch.fnmatchcase(alias, str(cond["alias"])):
        return False
    if "model" in cond and not fnmatch.fnmatchcase(alias, str(cond["model"])):
        return False
    if "agent" in cond:
        agent = (agent or extract_agent_name(headers)).lower()
        patterns = cond["agent"] if isinstance(cond["agent"], list) else [cond["agent"]]
        if not any(fnmatch.fnmatchcase(agent, str(p).lower()) for p in patterns):
            return False
    if payload is None and cond.keys() & {"min_tokens", "max_tokens", "has_images", "compacting"}:
        return None  # Discovery cannot know which request-dependent rule will win.
    if "min_tokens" in cond or "max_tokens" in cond:
        tokens = estimate_request_tokens(payload)
        if "min_tokens" in cond and tokens < cond["min_tokens"]:
            return False
        if "max_tokens" in cond and tokens > cond["max_tokens"]:
            return False
    if "has_images" in cond:
        if payload_has_images(payload) is not cond["has_images"]:
            return False
    if "compacting" in cond:
        if is_compacting_request(payload, headers) is not cond["compacting"]:
            return False
    if "time_window" in cond:
        if not _matches_time_window(cond["time_window"], now_wall):
            return False
    if "paused" in cond and cond["paused"] is False:
        return False
    return True


def synthesize_auto_pools(pools, *, strategy="smart"):
    """Build auto/<canonical_model> pools from at least two distinct active routes."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unsupported auto_pool_strategy: {strategy}")
    by_canonical = {}
    for alias, pool in pools.items():
        if pool.paused or alias.startswith("auto/") or pool.auto_synthesized:
            continue
        for target in pool.upstreams:
            canon = canonical_model_id(target.model)
            if not canon:
                continue
            by_canonical.setdefault(canon, []).append((alias, target, pool))

    synthesized = {}
    for canon, entries in by_canonical.items():
        auto_alias = f"auto/{canon}"
        if auto_alias in pools:
            continue
        distinct_routes = {alias for alias, _, _ in entries}
        if len(distinct_routes) < 2:
            continue
        seen_keys = set()
        combined = []
        cooldown = 60.0
        retry_statuses = set(DEFAULT_RETRY_STATUSES)
        for alias, target, pool in entries:
            dedup = (target.base, target.model, target.protocols, target.key)
            if dedup in seen_keys:
                continue
            seen_keys.add(dedup)
            combined.append(target)
            cooldown = pool.cooldown_seconds if len(combined) == 1 else min(cooldown, pool.cooldown_seconds)
            retry_statuses |= set(pool.retry_statuses)
        if len(combined) >= 2:
            synthesized[auto_alias] = RoutePool(
                alias=auto_alias,
                upstreams=tuple(combined),
                cooldown_seconds=cooldown,
                retry_statuses=frozenset(retry_statuses),
                strategy=strategy,
                stays="auto",
                rules=(),
                paused=False,
                auto_synthesized=True,
                quality_guard="strict" if any(p.quality_guard == "strict" for _, _, p in entries) else "observe",
            )
    return synthesized


class ModelRouter:
    """Stateful thread-safe upstream router with strategies, affinity, cooldowns, and rules."""

    EWMA_ALPHA = 0.3

    def __init__(
        self,
        pools,
        *,
        rules=None,
        group_aliases=(),
        auto_pools=True,
        auto_pool_strategy="smart",
        clock=None,
        wall_clock=None,
        rng=None,
    ):
        self._lock = threading.RLock()
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._rng = rng or random.Random()
        self.pools = dict(pools)
        if auto_pools:
            self.pools.update(synthesize_auto_pools(self.pools, strategy=auto_pool_strategy))
        self.global_rules = tuple(validate_routing_rule(r) for r in (rules or ()))
        self.group_aliases = frozenset(group_aliases)
        self._cooldowns = {}  # (alias, idx) -> monotonic deadline
        self._rotate_cursor = {}  # alias -> int
        self._stats = {}  # (alias, idx) -> _UpstreamStats
        self._session_pins = {}  # (alias, key) -> idx
        self._failovers = 0

    def _stat(self, alias, idx):
        return self._stats.setdefault((alias, idx), _UpstreamStats())

    def evaluate_rules(self, alias, payload, headers=None, *, agent=None, group_request=False):
        """Evaluate global and route-level conditional rules.

        Returns (resolved_alias, prefer_upstream_name). Raises RoutePausedError when paused.
        """
        now_wall = self._wall_clock()
        pool = self.pools.get(alias)
        if pool and pool.paused:
            raise RoutePausedError(f"route {alias} is currently paused")

        rules_to_check = list(self.global_rules)
        if pool and pool.rules:
            rules_to_check.extend(pool.rules)

        resolved_alias = alias
        prefer_upstream = None
        for rule in rules_to_check:
            matched = _rule_matches(rule, resolved_alias, payload, headers, now_wall, agent=agent)
            if matched is None:
                break
            if matched:
                target = rule.get("to")
                # Group resolution must reject a redirect even when the target is
                # disabled or is a group name with no corresponding upstream pool.
                if group_request and target and target != alias:
                    return target, None
                if target and target in self.group_aliases:
                    raise RoutePausedError("route groups cannot be routing rule destinations")
                if rule["action"] == "pause" or rule["when"].get("paused") is True:
                    if rule.get("to") and rule["to"] in self.pools:
                        resolved_alias = rule["to"]
                        prefer_upstream = rule.get("prefer_upstream")
                        break
                    raise RoutePausedError(f"route {resolved_alias} paused by routing rule")
                if rule.get("to"):
                    if rule["to"] in self.pools:
                        resolved_alias = rule["to"]
                if rule.get("prefer_upstream"):
                    prefer_upstream = rule["prefer_upstream"]
                break

        target_pool = self.pools.get(resolved_alias)
        if target_pool and target_pool.paused:
            raise RoutePausedError(f"route {resolved_alias} is currently paused")
        return resolved_alias, prefer_upstream

    def _effective_affinity_key(self, pool, payload, headers):
        stays = pool.stays
        if stays == "off":
            return None
        if stays == "turn":
            return derive_turn_key(payload, headers) or None
        if stays in {"session", "strict"}:
            return derive_session_key(payload, headers, explicit_only=False) or None
        # stays == "auto": honor explicit session headers/previous_response_id on any strategy,
        # and tool-call continuations; avoid overriding round-robin/weight/least_used on anonymous turns.
        explicit = derive_session_key(payload, headers, explicit_only=True)
        if explicit:
            return explicit
        if _is_tool_continuation(payload):
            return derive_turn_key(payload, headers) or None
        return None

    def _rank_healthy(self, alias, pool, healthy, payload):
        """Apply the pool's routing strategy to healthy [(idx, target), ...] candidates."""
        if len(healthy) <= 1:
            return list(healthy)
        strategy = pool.strategy

        if strategy == "order":
            return list(healthy)

        if strategy == "rotate":
            cursor = self._rotate_cursor.get(alias, 0) % len(healthy)
            self._rotate_cursor[alias] = (cursor + 1) % len(healthy)
            return healthy[cursor:] + healthy[:cursor]

        if strategy == "weight":
            remaining = list(healthy)
            ordered = []
            while remaining:
                weights = [max(0.0001, float(t.weight or 1.0)) for _, t in remaining]
                total = sum(weights)
                pick = self._rng.random() * total
                acc = 0.0
                chosen_pos = 0
                for pos, w in enumerate(weights):
                    acc += w
                    if pick <= acc:
                        chosen_pos = pos
                        break
                ordered.append(remaining.pop(chosen_pos))
            return ordered

        if strategy == "least_used":
            return sorted(
                healthy,
                key=lambda item: (
                    self._stat(alias, item[0]).active,
                    self._stat(alias, item[0]).total_requests,
                    item[0],
                ),
            )

        if strategy == "fastest":
            def speed_score(item):
                idx, _ = item
                st = self._stat(alias, idx)
                if st.samples == 0:
                    return 1.0  # neutral exploration baseline
                ttft = max(st.ewma_ttft_ms if st.ewma_ttft_ms is not None else (st.ewma_latency_ms or 200.0), 10.0)
                if st.ewma_tps is not None and st.ewma_tps > 0:
                    return (st.ewma_tps * 10.0) / ttft
                return 1000.0 / ttft
            return sorted(healthy, key=lambda item: (-speed_score(item), item[0]))

        if strategy == "cheapest":
            any_priced = any(
                t.input_cost_per_mtok is not None or t.output_cost_per_mtok is not None
                for _, t in healthy
            )
            if not any_priced:
                return list(healthy)
            def cost_key(item):
                idx, t = item
                if t.input_cost_per_mtok is None and t.output_cost_per_mtok is None:
                    return (float("inf"), float("inf"), idx)
                in_c = float(t.input_cost_per_mtok or 0.0)
                out_c = float(t.output_cost_per_mtok or 0.0)
                return (in_c + out_c, in_c, idx)
            return sorted(healthy, key=cost_key)

        if strategy == "fit":
            est_tokens = estimate_request_tokens(payload)
            if not any(t.context_window for _, t in healthy):
                return list(healthy)
            fitting = []
            unbounded = []
            too_small = []
            for item in healthy:
                _, t = item
                if t.context_window is None:
                    unbounded.append(item)
                elif t.context_window >= est_tokens:
                    fitting.append(item)
                else:
                    too_small.append(item)
            fitting.sort(key=lambda item: (item[1].context_window, item[0]))
            too_small.sort(key=lambda item: (-item[1].context_window, item[0]))
            return fitting + unbounded + too_small

        if strategy == "drain":
            now_ts = self._wall_clock().timestamp()
            def drain_key(item):
                idx, t = item
                st = self._stat(alias, idx)
                exhausted = 1 if (t.quota_limit is not None and st.quota_used >= t.quota_limit) else 0
                draining = 1 if t.draining else 0
                has_reset = 0 if (t.quota_reset_at is not None and t.quota_reset_at > now_ts) else 1
                reset_val = t.quota_reset_at if has_reset == 0 else float("inf")
                remaining_ratio = (
                    (st.quota_used / max(1, t.quota_limit)) if t.quota_limit is not None else 0.0
                )
                return (draining, exhausted, has_reset, reset_val, remaining_ratio, idx)
            return sorted(healthy, key=drain_key)

        # strategy == "smart": composite score combining fit, speed, cost, load, weight, and errors.
        est_tokens = estimate_request_tokens(payload)
        costs = [
            float(t.input_cost_per_mtok or 0.0) + float(t.output_cost_per_mtok or 0.0)
            for _, t in healthy
            if t.input_cost_per_mtok is not None or t.output_cost_per_mtok is not None
        ]
        max_cost = max(costs) if costs else 0.0

        def smart_score(item):
            idx, t = item
            st = self._stat(alias, idx)
            score = 0.0
            # Context window fit penalty if prompt exceeds window.
            if t.context_window is not None and est_tokens > t.context_window:
                score -= 100.0
            if t.draining:
                score -= 50.0
            if t.quota_limit is not None and st.quota_used >= t.quota_limit:
                score -= 40.0
            # Speed bonus from EWMA TTFT/TPS.
            if st.samples > 0:
                ttft = max(st.ewma_ttft_ms if st.ewma_ttft_ms is not None else (st.ewma_latency_ms or 200.0), 10.0)
                tps = st.ewma_tps or 0.0
                score += min(30.0, (tps * 0.25) + (3000.0 / ttft))
            else:
                score += 10.0
            # Cost efficiency bonus (lower cost gets up to +15).
            if max_cost > 0 and (t.input_cost_per_mtok is not None or t.output_cost_per_mtok is not None):
                my_cost = float(t.input_cost_per_mtok or 0.0) + float(t.output_cost_per_mtok or 0.0)
                score += 15.0 * (1.0 - (my_cost / max_cost))
            # Weight preference and active concurrency penalty.
            score += min(10.0, float(t.weight or 1.0))
            score -= st.active * 5.0
            score -= min(20.0, st.errors * 2.0)
            return (-score, idx)

        return sorted(healthy, key=smart_score)

    def select_upstreams(self, alias, payload=None, headers=None, *, prefer_upstream=None, native_required=None):
        """Return ordered list of (upstream_index, UpstreamTarget) candidates."""
        pool = self.pools[alias]
        if pool.paused:
            raise RoutePausedError(f"route {alias} is currently paused")
        now = self._clock()
        with self._lock:
            healthy, cooling = [], []
            for idx, target in enumerate(pool.upstreams):
                if native_required and native_required not in target.protocols:
                    continue
                deadline = self._cooldowns.get((alias, idx), 0.0)
                if deadline > now:
                    cooling.append((deadline, idx, target))
                else:
                    healthy.append((idx, target))
            cooling.sort(key=lambda item: item[0])
            cooling_list = [(idx, target) for _, idx, target in cooling]

            affinity_key = self._effective_affinity_key(pool, payload or {}, headers)
            pinned_idx = self._session_pins.get((alias, affinity_key)) if affinity_key else None

            if pinned_idx is not None and 0 <= pinned_idx < len(pool.upstreams):
                if pool.stays == "strict":
                    if native_required and native_required not in pool.upstreams[pinned_idx].protocols:
                        return []
                    return [(pinned_idx, pool.upstreams[pinned_idx])]
                # If pinned upstream is healthy, put it first while keeping fallback order for resilience.
                healthy_indices = {idx for idx, _ in healthy}
                if pinned_idx in healthy_indices:
                    rest = [item for item in healthy if item[0] != pinned_idx]
                    ranked_rest = self._rank_healthy(alias, pool, rest, payload or {})
                    ordered = [(pinned_idx, pool.upstreams[pinned_idx])] + ranked_rest + cooling_list
                    return self._apply_prefer(ordered, prefer_upstream)

            ranked_healthy = self._rank_healthy(alias, pool, healthy, payload or {})
            ordered = ranked_healthy + cooling_list
            ordered = self._apply_prefer(ordered, prefer_upstream)
            if pool.stays == "strict" and affinity_key and ordered:
                # Pin immediately on first strict selection so mid-request failure cannot cross-failover.
                first_idx = ordered[0][0]
                self._session_pins[(alias, affinity_key)] = first_idx
                return [ordered[0]]
            return ordered

    @staticmethod
    def _apply_prefer(ordered, prefer_upstream):
        if not prefer_upstream:
            return ordered
        preferred = [item for item in ordered if item[1].name == prefer_upstream]
        others = [item for item in ordered if item[1].name != prefer_upstream]
        return preferred + others

    def acquire(self, alias, idx):
        with self._lock:
            st = self._stat(alias, idx)
            st.active += 1
            st.total_requests += 1
            st.quota_used += 1

    def release(self, alias, idx):
        with self._lock:
            st = self._stat(alias, idx)
            st.active = max(0, st.active - 1)

    def record_success(self, alias, idx, *, payload=None, headers=None):
        pool = self.pools.get(alias)
        with self._lock:
            self._cooldowns.pop((alias, idx), None)
            if pool:
                key = self._effective_affinity_key(pool, payload or {}, headers)
                if key:
                    self._session_pins[(alias, key)] = idx

    def record_metrics(self, alias, idx, *, ttft_ms=0.0, tps=0.0, latency_ms=0.0):
        alpha = self.EWMA_ALPHA
        with self._lock:
            st = self._stat(alias, idx)
            st.samples += 1
            if ttft_ms and ttft_ms > 0:
                st.ewma_ttft_ms = ttft_ms if st.ewma_ttft_ms is None else (alpha * ttft_ms + (1.0 - alpha) * st.ewma_ttft_ms)
            if tps and tps > 0:
                st.ewma_tps = tps if st.ewma_tps is None else (alpha * tps + (1.0 - alpha) * st.ewma_tps)
            if latency_ms and latency_ms > 0:
                st.ewma_latency_ms = latency_ms if st.ewma_latency_ms is None else (alpha * latency_ms + (1.0 - alpha) * st.ewma_latency_ms)

    def mark_cooldown(self, alias, idx, *, retry_after_seconds=None, headers=None):
        pool = self.pools.get(alias)
        if not pool:
            return 0.0
        if retry_after_seconds is not None:
            delay = min(max(0.0, float(retry_after_seconds)), MAX_UPSTREAM_COOLDOWN_SECONDS)
        else:
            delay = parse_retry_after(headers, pool.cooldown_seconds, now_wall=self._wall_clock())
        with self._lock:
            st = self._stat(alias, idx)
            st.errors += 1
            if delay > 0:
                self._cooldowns[(alias, idx)] = self._clock() + delay
        return delay

    def clear_cooldown(self, alias, idx):
        with self._lock:
            return 1 if self._cooldowns.pop((alias, idx), None) is not None else 0

    def unrest(self, alias, upstream_index=None):
        """Manually clear cooldown(s) for an alias (or specific upstream_index)."""
        if alias not in self.pools:
            raise KeyError(f"unknown route alias: {alias}")
        pool = self.pools[alias]
        with self._lock:
            if upstream_index is not None:
                if type(upstream_index) is not int or not (0 <= upstream_index < len(pool.upstreams)):
                    raise ValueError("upstream_index out of range")
                return 1 if self._cooldowns.pop((alias, upstream_index), None) is not None else 0
            cleared = 0
            for idx in range(len(pool.upstreams)):
                if self._cooldowns.pop((alias, idx), None) is not None:
                    cleared += 1
            return cleared

    def unrest_all(self):
        """Manually clear all active cooldowns across all routes."""
        with self._lock:
            count = len(self._cooldowns)
            self._cooldowns.clear()
            return count

    def record_failover(self):
        with self._lock:
            self._failovers += 1

    @property
    def failovers(self):
        with self._lock:
            return self._failovers

    def status_snapshot(self):
        now = self._clock()
        routes = {}
        with self._lock:
            for alias, pool in self.pools.items():
                entries = []
                for idx, target in enumerate(pool.upstreams):
                    rem = max(0.0, self._cooldowns.get((alias, idx), 0.0) - now)
                    st = self._stats.get((alias, idx))
                    entries.append({
                        "index": idx,
                        "name": target.name,
                        "model": target.model,
                        "protocols": list(target.protocols),
                        "healthy": rem == 0.0,
                        "cooldown_remaining_s": round(rem, 1),
                        "weight": target.weight,
                        "context_window": target.context_window,
                        "ewma_ttft_ms": round(st.ewma_ttft_ms, 1) if (st and st.ewma_ttft_ms is not None) else 0.0,
                        "ewma_tps": round(st.ewma_tps, 1) if (st and st.ewma_tps is not None) else 0.0,
                        "active_requests": st.active if st else 0,
                    })
                routes[alias] = {
                    "strategy": pool.strategy,
                    "stays": pool.stays,
                    "cooldown_seconds": pool.cooldown_seconds,
                    "retry_statuses": sorted(pool.retry_statuses),
                    "upstreams": entries,
                    "auto_synthesized": pool.auto_synthesized,
                    "paused": pool.paused,
                    "quality_guard": pool.quality_guard,
                }
            return routes, self._failovers
