"""Context Window Anatomy Analyzer for Avalon / RelayDesk.

Breaks down any LLM request, roundtable session, or structured handoff payload
into deterministic token-estimate segments:
- ``system_tokens``
- ``mcp_tools_tokens``
- ``skills_tokens``
- ``files_tokens``
- ``tool_output_tokens``
- ``chat_tokens``
- ``cached_tokens``
- ``total_tokens``
- ``cache_score`` (0-100)
- ``leanness_score`` (0-100)
- ``tips`` (actionable optimization guidance)

Never persists or echoes back private prompts, raw file contents, or secrets.
"""
from contextlib import closing
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs

from .fs_compat import atomic_replace, atomic_write_text, ensure_private_file_permissions
from .store import Fault


DEFAULT_CONTEXT_LIMIT = 200_000
MIN_CONTEXT_LIMIT = 1024
MAX_CONTEXT_LIMIT = 10_000_000

CONTEXT_SETTINGS_FILENAME = "context-settings.json"

DEFAULT_WARN_PCT = 70
DEFAULT_COMPACT_SUGGEST_PCT = 75
DEFAULT_CRIT_PCT = 90
MIN_THRESHOLD_PCT = 10
MAX_THRESHOLD_PCT = 100

DEFAULT_ROUNDTABLE_RAW_BUDGET_BYTES = 24576
MIN_ROUNDTABLE_RAW_BUDGET_BYTES = 4096
MAX_ROUNDTABLE_RAW_BUDGET_BYTES = 262144

DEFAULT_ROUNDTABLE_TOTAL_BUDGET_BYTES = 48000
MIN_ROUNDTABLE_TOTAL_BUDGET_BYTES = 8192
MAX_ROUNDTABLE_TOTAL_BUDGET_BYTES = 524288

DEFAULT_SABER_MAX_HISTORY_TOKENS = 6000
MIN_SABER_MAX_HISTORY_TOKENS = 256
MAX_SABER_MAX_HISTORY_TOKENS = 128_000

DEFAULT_CONTEXT_SETTINGS = {
    "default_context_limit": DEFAULT_CONTEXT_LIMIT,
    "model_overrides": {},
    "warn_pct": DEFAULT_WARN_PCT,
    "compact_suggest_pct": DEFAULT_COMPACT_SUGGEST_PCT,
    "crit_pct": DEFAULT_CRIT_PCT,
    "roundtable_raw_budget_bytes": DEFAULT_ROUNDTABLE_RAW_BUDGET_BYTES,
    "roundtable_total_budget_bytes": DEFAULT_ROUNDTABLE_TOTAL_BUDGET_BYTES,
    "saber_max_history_tokens": DEFAULT_SABER_MAX_HISTORY_TOKENS,
}

# Built-in reference table of real context window sizes for mainstream LLM families.
# Keys are lowercase canonical model names/prefixes used for prefix/substring matching and UI hints.
KNOWN_MODEL_WINDOWS = {
    "claude-opus-4": 200_000,
    "claude-sonnet-4": 200_000,
    "claude-haiku-4": 200_000,
    "claude-3-7-sonnet": 200_000,
    "claude-3-5-sonnet": 200_000,
    "claude-3-5-haiku": 200_000,
    "claude-3-opus": 200_000,
    "claude": 200_000,
    "gpt-5": 400_000,
    "gpt-4.1": 1_047_576,
    "gpt-4.1-mini": 1_047_576,
    "gpt-4.1-nano": 1_047_576,
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4-turbo": 128_000,
    "o3": 200_000,
    "o3-mini": 200_000,
    "o4-mini": 200_000,
    "o1": 200_000,
    "gemini-2.5-pro": 1_048_576,
    "gemini-2.5-flash": 1_048_576,
    "gemini-2.5": 1_048_576,
    "gemini-2.0-flash": 1_048_576,
    "gemini-2.0": 1_048_576,
    "gemini-1.5-pro": 1_048_576,
    "gemini-1.5-flash": 1_048_576,
    "gemini-1.5": 1_048_576,
    "deepseek-chat": 128_000,
    "deepseek-reasoner": 128_000,
    "deepseek": 128_000,
    "qwen3": 128_000,
    "qwen2.5": 128_000,
    "kimi-k2": 128_000,
    "glm-4": 128_000,
    "llama-3.3": 128_000,
    "mistral-large": 128_000,
}

_EXTRA_MODEL_WINDOW_ALIASES = {
    "opus-4": 200_000,
    "sonnet-4": 200_000,
    "haiku-4": 200_000,
}

_MODEL_MATCH_SEPS = frozenset("-_.:/@ ")

_SKILL_BLOCK_RE = re.compile(
    r"(?is)<skills>.*?</skills>|(?:^|\n)#{1,3}\s*(?:available\s+skills|skills)\b.*?(?=\n#{1,2}\s|\Z)"
    r"|SKILL\.md[^\n]*(?:\n[^\n]*){0,8}"
)
_VOLATILE_SYS_RE = re.compile(
    r"(?i)\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
)
_FILE_BLOCK_RE = re.compile(
    r"(?is)<file\b[^>]*>.*?</file>|(?:^|\n)diff --git .*?(?=\ndiff --git |\Z)"
    r"|```[a-zA-Z0-9_+-]*\n[\s\S]{400,}?```"
)

SEGMENT_LABELS = (
    ("system_tokens", "System Prompt"),
    ("mcp_tools_tokens", "MCP & Tool Schemas"),
    ("skills_tokens", "Skills"),
    ("files_tokens", "Files & Context"),
    ("tool_output_tokens", "Tool Outputs"),
    ("chat_tokens", "Chat History"),
)


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def estimate_tokens(value):
    """Estimate token count for text or structured JSON using CJK + ASCII heuristics."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return 1
    if isinstance(value, (int, float)):
        return max(1, math.ceil(len(str(value)) / 4.0))
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            text = str(value)
    if not text:
        return 0
    cjk = 0
    for ch in text:
        code = ord(ch)
        if (0x4E00 <= code <= 0x9FFF) or (0x3400 <= code <= 0x4DBF) or (0x3000 <= code <= 0x30FF) or (0xFF00 <= code <= 0xFFEF):
            cjk += 1
    other = len(text) - cjk
    return max(1, math.ceil(cjk * 0.7 + other / 4.0))


def _flatten_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            chunk = _flatten_text(item)
            if chunk:
                parts.append(chunk)
        return "\n".join(parts)
    if isinstance(value, dict):
        parts = []
        for key in ("text", "content", "input", "output", "summary", "excerpt", "thinking", "arguments"):
            if key in value and value[key] is not None:
                chunk = _flatten_text(value[key])
                if chunk:
                    parts.append(chunk)
        if not parts:
            try:
                return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError):
                return ""
        return "\n".join(parts)
    return str(value)


def _split_system_and_skills(text):
    """Separate embedded skill blocks from system prompt text."""
    if not text:
        return 0, 0, False
    skills_chars = 0
    matches = list(_SKILL_BLOCK_RE.finditer(text))
    if matches:
        remainder_parts = []
        last = 0
        for m in matches:
            remainder_parts.append(text[last:m.start()])
            skills_chars += estimate_tokens(m.group(0))
            last = m.end()
        remainder_parts.append(text[last:])
        sys_text = "".join(remainder_parts)
    else:
        sys_text = text
    has_volatile = bool(_VOLATILE_SYS_RE.search(sys_text))
    return estimate_tokens(sys_text), skills_chars, has_volatile


def _split_files_and_chat(text):
    """Separate inline file/diff/large-code dumps from regular chat text."""
    if not text:
        return 0, 0
    matches = list(_FILE_BLOCK_RE.finditer(text))
    if not matches:
        return 0, estimate_tokens(text)
    file_tok = 0
    chat_parts = []
    last = 0
    for m in matches:
        chat_parts.append(text[last:m.start()])
        file_tok += estimate_tokens(m.group(0))
        last = m.end()
    chat_parts.append(text[last:])
    return file_tok, estimate_tokens("".join(chat_parts))


def _nonneg_int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
        return int(round(value))
    return None


def _default_context_settings():
    return {
        "default_context_limit": DEFAULT_CONTEXT_LIMIT,
        "model_overrides": {},
        "warn_pct": DEFAULT_WARN_PCT,
        "compact_suggest_pct": DEFAULT_COMPACT_SUGGEST_PCT,
        "crit_pct": DEFAULT_CRIT_PCT,
        "roundtable_raw_budget_bytes": DEFAULT_ROUNDTABLE_RAW_BUDGET_BYTES,
        "roundtable_total_budget_bytes": DEFAULT_ROUNDTABLE_TOTAL_BUDGET_BYTES,
        "saber_max_history_tokens": DEFAULT_SABER_MAX_HISTORY_TOKENS,
    }


def _strict_int_in_range(value, field_name, min_val, max_val):
    if isinstance(value, bool) or not isinstance(value, int):
        raise Fault(400, f"{field_name} 须为整数（范围 {min_val}..{max_val}）")
    if not (min_val <= value <= max_val):
        raise Fault(400, f"{field_name} 超出合法范围（{min_val}..{max_val}）")
    return int(value)


def _strict_pct_in_range(value, field_name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise Fault(400, f"{field_name} 须为 {MIN_THRESHOLD_PCT}..{MAX_THRESHOLD_PCT} 的数值")
    if not (MIN_THRESHOLD_PCT <= value <= MAX_THRESHOLD_PCT):
        raise Fault(400, f"{field_name} 超出合法范围（{MIN_THRESHOLD_PCT}..{MAX_THRESHOLD_PCT}）")
    if isinstance(value, int) or float(value).is_integer():
        return int(round(value))
    return round(float(value), 1)


def _validate_model_overrides(raw):
    if not isinstance(raw, dict):
        raise Fault(400, "model_overrides 须为模型/路由别名到上下文上限的 JSON 对象")
    if len(raw) > 256:
        raise Fault(400, "model_overrides 最多支持 256 条覆盖项")
    cleaned = {}
    for raw_key, raw_val in raw.items():
        if not isinstance(raw_key, str):
            raise Fault(400, "model_overrides 键名须为字符串")
        key = raw_key.strip()
        if not key or len(key) > 128 or any(ch in key for ch in ("\x00", "\r", "\n")):
            raise Fault(400, f"model_overrides 模型/别名格式无效：{raw_key!r}")
        cleaned[key] = _strict_int_in_range(
            raw_val,
            f"model_overrides[{key}]",
            MIN_CONTEXT_LIMIT,
            MAX_CONTEXT_LIMIT,
        )
    return cleaned


def validate_context_settings(payload, *, base=None):
    """Validate and merge a context settings update payload into a normalized settings dict."""
    if not isinstance(payload, dict):
        raise Fault(400, "上下文配置负载须为 JSON 对象")
    unknown_keys = sorted(k for k in payload.keys() if k not in DEFAULT_CONTEXT_SETTINGS)
    if unknown_keys:
        raise Fault(400, f"上下文配置包含未知字段：{', '.join(unknown_keys)}")
    merged = _default_context_settings()
    if isinstance(base, dict):
        merged.update(
            {
                "default_context_limit": base.get("default_context_limit", DEFAULT_CONTEXT_LIMIT),
                "model_overrides": dict(base.get("model_overrides") or {}),
                "warn_pct": base.get("warn_pct", DEFAULT_WARN_PCT),
                "compact_suggest_pct": base.get("compact_suggest_pct", DEFAULT_COMPACT_SUGGEST_PCT),
                "crit_pct": base.get("crit_pct", DEFAULT_CRIT_PCT),
                "roundtable_raw_budget_bytes": base.get(
                    "roundtable_raw_budget_bytes", DEFAULT_ROUNDTABLE_RAW_BUDGET_BYTES
                ),
                "roundtable_total_budget_bytes": base.get(
                    "roundtable_total_budget_bytes", DEFAULT_ROUNDTABLE_TOTAL_BUDGET_BYTES
                ),
                "saber_max_history_tokens": base.get(
                    "saber_max_history_tokens", DEFAULT_SABER_MAX_HISTORY_TOKENS
                ),
            }
        )

    if "default_context_limit" in payload:
        merged["default_context_limit"] = _strict_int_in_range(
            payload["default_context_limit"],
            "default_context_limit",
            MIN_CONTEXT_LIMIT,
            MAX_CONTEXT_LIMIT,
        )
    if "model_overrides" in payload:
        merged["model_overrides"] = _validate_model_overrides(payload["model_overrides"])
    if "warn_pct" in payload:
        merged["warn_pct"] = _strict_pct_in_range(payload["warn_pct"], "warn_pct")
    if "compact_suggest_pct" in payload:
        merged["compact_suggest_pct"] = _strict_pct_in_range(
            payload["compact_suggest_pct"], "compact_suggest_pct"
        )
    if "crit_pct" in payload:
        merged["crit_pct"] = _strict_pct_in_range(payload["crit_pct"], "crit_pct")
    if "roundtable_raw_budget_bytes" in payload:
        merged["roundtable_raw_budget_bytes"] = _strict_int_in_range(
            payload["roundtable_raw_budget_bytes"],
            "roundtable_raw_budget_bytes",
            MIN_ROUNDTABLE_RAW_BUDGET_BYTES,
            MAX_ROUNDTABLE_RAW_BUDGET_BYTES,
        )
    if "roundtable_total_budget_bytes" in payload:
        merged["roundtable_total_budget_bytes"] = _strict_int_in_range(
            payload["roundtable_total_budget_bytes"],
            "roundtable_total_budget_bytes",
            MIN_ROUNDTABLE_TOTAL_BUDGET_BYTES,
            MAX_ROUNDTABLE_TOTAL_BUDGET_BYTES,
        )
    if "saber_max_history_tokens" in payload:
        merged["saber_max_history_tokens"] = _strict_int_in_range(
            payload["saber_max_history_tokens"],
            "saber_max_history_tokens",
            MIN_SABER_MAX_HISTORY_TOKENS,
            MAX_SABER_MAX_HISTORY_TOKENS,
        )

    if merged["warn_pct"] > merged["crit_pct"]:
        raise Fault(400, "warn_pct 不能大于 crit_pct（须满足 10 <= warn_pct <= compact_suggest_pct <= crit_pct <= 100）")
    if not (merged["warn_pct"] <= merged["compact_suggest_pct"] <= merged["crit_pct"]):
        raise Fault(
            400,
            "compact_suggest_pct 须介于 warn_pct 与 crit_pct 之间（须满足 10 <= warn_pct <= compact_suggest_pct <= crit_pct <= 100）",
        )

    return merged


def _coerce_loaded_settings(raw):
    """Best-effort normalization when reading persisted context-settings.json from disk."""
    cfg = _default_context_settings()
    if not isinstance(raw, dict):
        return cfg

    def _safe_int(key, default, min_val, max_val):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and min_val <= val <= max_val:
            return int(val)
        return default

    def _safe_pct(key, default):
        val = raw.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            if MIN_THRESHOLD_PCT <= val <= MAX_THRESHOLD_PCT:
                return int(round(val)) if (isinstance(val, int) or float(val).is_integer()) else round(float(val), 1)
        return default

    cfg["default_context_limit"] = _safe_int(
        "default_context_limit", DEFAULT_CONTEXT_LIMIT, MIN_CONTEXT_LIMIT, MAX_CONTEXT_LIMIT
    )
    overrides = {}
    raw_ov = raw.get("model_overrides")
    if isinstance(raw_ov, dict):
        for k, v in list(raw_ov.items())[:256]:
            if (
                isinstance(k, str)
                and k.strip()
                and len(k.strip()) <= 128
                and not any(ch in k for ch in ("\x00", "\r", "\n"))
                and isinstance(v, int)
                and not isinstance(v, bool)
                and MIN_CONTEXT_LIMIT <= v <= MAX_CONTEXT_LIMIT
            ):
                overrides[k.strip()] = int(v)
    cfg["model_overrides"] = overrides
    cfg["warn_pct"] = _safe_pct("warn_pct", DEFAULT_WARN_PCT)
    cfg["compact_suggest_pct"] = _safe_pct("compact_suggest_pct", DEFAULT_COMPACT_SUGGEST_PCT)
    cfg["crit_pct"] = _safe_pct("crit_pct", DEFAULT_CRIT_PCT)
    if cfg["warn_pct"] > cfg["crit_pct"]:
        cfg["warn_pct"] = DEFAULT_WARN_PCT
        cfg["compact_suggest_pct"] = DEFAULT_COMPACT_SUGGEST_PCT
        cfg["crit_pct"] = DEFAULT_CRIT_PCT
    elif not (cfg["warn_pct"] <= cfg["compact_suggest_pct"] <= cfg["crit_pct"]):
        cfg["compact_suggest_pct"] = max(cfg["warn_pct"], min(cfg["crit_pct"], cfg["compact_suggest_pct"]))
    cfg["roundtable_raw_budget_bytes"] = _safe_int(
        "roundtable_raw_budget_bytes",
        DEFAULT_ROUNDTABLE_RAW_BUDGET_BYTES,
        MIN_ROUNDTABLE_RAW_BUDGET_BYTES,
        MAX_ROUNDTABLE_RAW_BUDGET_BYTES,
    )
    cfg["roundtable_total_budget_bytes"] = _safe_int(
        "roundtable_total_budget_bytes",
        DEFAULT_ROUNDTABLE_TOTAL_BUDGET_BYTES,
        MIN_ROUNDTABLE_TOTAL_BUDGET_BYTES,
        MAX_ROUNDTABLE_TOTAL_BUDGET_BYTES,
    )
    cfg["saber_max_history_tokens"] = _safe_int(
        "saber_max_history_tokens",
        DEFAULT_SABER_MAX_HISTORY_TOKENS,
        MIN_SABER_MAX_HISTORY_TOKENS,
        MAX_SABER_MAX_HISTORY_TOKENS,
    )
    return cfg


def context_settings_path(state_dir):
    return Path(state_dir) / CONTEXT_SETTINGS_FILENAME


def load_context_settings(state_dir) -> dict:
    """Load persisted context settings from `<state_dir>/context-settings.json`, falling back to defaults."""
    if state_dir is None:
        return _default_context_settings()
    try:
        path = context_settings_path(state_dir)
        if not path.is_file() or path.is_symlink():
            return _default_context_settings()
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return _default_context_settings()
    return _coerce_loaded_settings(raw)


def save_context_settings(state_dir, payload) -> dict:
    """Validate and atomically persist context settings to `<state_dir>/context-settings.json` (0600)."""
    if state_dir is None:
        raise Fault(400, "缺少 state_dir，无法持久化上下文配置")
    target = context_settings_path(state_dir)
    if target.is_symlink():
        raise Fault(400, "上下文配置文件路径不允许符号链接")
    current = load_context_settings(state_dir)
    normalized = validate_context_settings(payload, base=current)
    encoded = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(target, encoded, encoding="utf-8", mode=0o600, create_parents=True)
    ensure_private_file_permissions(target, 0o600)
    return {
        **normalized,
        "model_overrides": dict(normalized["model_overrides"]),
    }


def _read_profile_env_file(path: Path) -> dict[str, str]:
    """Read an optional local KEY=VALUE profile env file (never follows symlinks)."""
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        if path.stat().st_size > 256 * 1024:
            return {}
        raw = path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        k = k.strip()
        if not k:
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
            try:
                parsed = json.loads(v)
                v = parsed if isinstance(parsed, str) else v[1:-1]
            except ValueError:
                v = v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        elif len(v) >= 2 and v[0] == "'" and v[-1] == "'":
            v = v[1:-1]
        if v:
            out[k] = v
    return out


def _read_gateway_window_metadata(state_dir):
    """Read declared `context_window` values and upstream model hints from `.relay/model-profiles/gateway.json`."""
    gateway_windows = {}
    alias_models = {}
    if state_dir is None:
        return gateway_windows, alias_models
    profile_dir = Path(state_dir) / "model-profiles"
    try:
        gw_cfg = profile_dir / "gateway.json"
        if not gw_cfg.is_file() or gw_cfg.is_symlink():
            return gateway_windows, alias_models
        cfg = json.loads(gw_cfg.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return gateway_windows, alias_models
    if not isinstance(cfg, dict):
        return gateway_windows, alias_models

    profile_env: dict[str, str] = {}
    profile_env.update(_read_profile_env_file(profile_dir / "gateway.env"))
    profile_env.update(_read_profile_env_file(profile_dir / "secrets.env"))

    route_maps = []
    for key in ("models", "routes"):
        section = cfg.get(key)
        if isinstance(section, dict):
            route_maps.append(section)

    for section in route_maps:
        for alias, route in section.items():
            if not isinstance(alias, str) or not alias.strip() or not isinstance(route, dict):
                continue
            clean_alias = alias.strip()
            raw_upstreams = route.get("upstreams")
            upstreams = raw_upstreams if isinstance(raw_upstreams, list) else [route]
            alias_windows = []
            models_for_alias = []
            for spec in upstreams:
                if not isinstance(spec, dict):
                    continue
                model_name = None
                if isinstance(spec.get("model"), str) and spec["model"].strip():
                    model_name = spec["model"].strip()
                elif isinstance(spec.get("model_env"), str) and spec["model_env"].strip():
                    env_key = spec["model_env"].strip()
                    env_val = (profile_env.get(env_key) or os.environ.get(env_key, "")).strip()
                    if env_val:
                        model_name = env_val
                if model_name and model_name not in models_for_alias:
                    models_for_alias.append(model_name)
                cw = spec.get("context_window")
                if isinstance(cw, int) and not isinstance(cw, bool) and cw >= 1:
                    alias_windows.append(cw)
                    if model_name:
                        prev = gateway_windows.get(model_name, 0)
                        if cw > prev:
                            gateway_windows[model_name] = cw
            if alias_windows:
                prev = gateway_windows.get(clean_alias, 0)
                best = max(alias_windows)
                if best > prev:
                    gateway_windows[clean_alias] = best
            if models_for_alias:
                alias_models[clean_alias] = models_for_alias

    return gateway_windows, alias_models


def load_gateway_model_windows(state_dir) -> dict[str, int]:
    """Return `{alias_or_model: context_window}` declared in `<state_dir>/model-profiles/gateway.json`."""
    windows, _ = _read_gateway_window_metadata(state_dir)
    return windows


def _match_known_model_window(name):
    """Match a model/alias name against `KNOWN_MODEL_WINDOWS` via exact, prefix, and substring rules."""
    if not isinstance(name, str) or not name.strip():
        return None
    norm = name.strip().lower()
    tail = norm.rsplit("/", 1)[-1].strip()
    table = {**_EXTRA_MODEL_WINDOW_ALIASES, **KNOWN_MODEL_WINDOWS}

    if norm in table:
        return int(table[norm])
    if tail in table:
        return int(table[tail])

    # Longest-key-first prefix match on normalized name or provider-stripped tail.
    sorted_keys = sorted(table.keys(), key=len, reverse=True)
    for key in sorted_keys:
        for candidate in (tail, norm):
            if not candidate.startswith(key):
                continue
            if len(candidate) == len(key):
                return int(table[key])
            nxt = candidate[len(key)]
            if nxt in _MODEL_MATCH_SEPS:
                return int(table[key])
            # Allow family prefixes ending with a letter followed directly by digits (e.g. claude3, qwen2).
            if len(key) >= 4 and key[-1].isalpha() and nxt.isdigit():
                return int(table[key])

    # Longest-key-first substring match with word-boundary protection for short model codes (e.g. o1, o3).
    for key in sorted_keys:
        idx = norm.find(key)
        while idx != -1:
            before_ok = idx == 0 or not norm[idx - 1].isalnum()
            end = idx + len(key)
            after_ok = end == len(norm) or not norm[end].isalnum()
            if len(key) < 4:
                if before_ok and after_ok:
                    return int(table[key])
            else:
                if before_ok and (after_ok or (key[-1].isalpha() and norm[end].isdigit())):
                    return int(table[key])
                if len(key) >= 6:
                    return int(table[key])
            idx = norm.find(key, idx + 1)

    return None


def resolve_model_max_context(model=None, alias=None, *, state_dir=None, gateway_windows=None):
    """Resolve the real context window limit for a model/alias from gateway.json and KNOWN_MODEL_WINDOWS."""
    model_str = str(model or "").strip()
    alias_str = str(alias or "").strip()
    if not model_str and not alias_str:
        return None

    if gateway_windows is None:
        gw_win, alias_models = _read_gateway_window_metadata(state_dir)
    else:
        gw_win = dict(gateway_windows) if isinstance(gateway_windows, dict) else {}
        _, alias_models = _read_gateway_window_metadata(state_dir) if state_dir is not None else ({}, {})

    gw_ci = {str(k).strip().casefold(): int(v) for k, v in gw_win.items() if isinstance(v, int) and not isinstance(v, bool) and v >= 1}

    # 1. Explicit gateway.json context_window takes priority (model first, then route alias).
    if model_str and model_str.casefold() in gw_ci:
        return gw_ci[model_str.casefold()]
    if alias_str and alias_str.casefold() in gw_ci:
        return gw_ci[alias_str.casefold()]

    # 2. Known built-in model window table on model name.
    if model_str:
        matched = _match_known_model_window(model_str)
        if matched is not None:
            return matched

    # 3. Route alias upstream models declared in gateway.json (without explicit context_window), or alias itself.
    if alias_str:
        alias_ci_models = {k.casefold(): v for k, v in alias_models.items()}
        upstream_models = alias_ci_models.get(alias_str.casefold()) or []
        inferred = [w for m in upstream_models if (w := _match_known_model_window(m)) is not None]
        if inferred:
            return max(inferred)
        matched_alias = _match_known_model_window(alias_str)
        if matched_alias is not None:
            return matched_alias

    return None


def resolve_context_limit(
    *,
    state_dir=None,
    settings=None,
    explicit_limit=None,
    model=None,
    alias=None,
    gateway_windows=None,
) -> dict:
    """Resolve effective context limit via: explicit > model_overrides[model/alias] > default_context_limit > DEFAULT_CONTEXT_LIMIT."""
    cfg = _coerce_loaded_settings(settings) if isinstance(settings, dict) else load_context_settings(state_dir)
    model_str = str(model or "").strip()
    alias_str = str(alias or "").strip()

    raw_explicit = _nonneg_int(explicit_limit)
    overrides_ci = {
        str(k).strip().casefold(): int(v)
        for k, v in (cfg.get("model_overrides") or {}).items()
        if isinstance(v, int) and not isinstance(v, bool) and v > 0
    }

    if raw_explicit is not None and raw_explicit > 0:
        context_limit = max(MIN_CONTEXT_LIMIT, min(MAX_CONTEXT_LIMIT, raw_explicit))
        limit_source = "explicit"
    elif model_str and model_str.casefold() in overrides_ci:
        context_limit = max(MIN_CONTEXT_LIMIT, min(MAX_CONTEXT_LIMIT, overrides_ci[model_str.casefold()]))
        limit_source = "override"
    elif alias_str and alias_str.casefold() in overrides_ci:
        context_limit = max(MIN_CONTEXT_LIMIT, min(MAX_CONTEXT_LIMIT, overrides_ci[alias_str.casefold()]))
        limit_source = "override"
    else:
        configured_default = cfg.get("default_context_limit", DEFAULT_CONTEXT_LIMIT)
        clamped_default = max(MIN_CONTEXT_LIMIT, min(MAX_CONTEXT_LIMIT, int(configured_default)))
        if clamped_default != DEFAULT_CONTEXT_LIMIT:
            context_limit = clamped_default
            limit_source = "global"
        else:
            context_limit = DEFAULT_CONTEXT_LIMIT
            limit_source = "default"

    model_max_context = resolve_model_max_context(
        model=model_str or None,
        alias=alias_str or None,
        state_dir=state_dir,
        gateway_windows=gateway_windows,
    )
    exceeds_model_window = bool(model_max_context is not None and context_limit > model_max_context)

    return {
        "context_limit": context_limit,
        "limit_source": limit_source,
        "model_max_context": model_max_context,
        "exceeds_model_window": exceeds_model_window,
        "thresholds": {
            "warn_pct": cfg["warn_pct"],
            "compact_suggest_pct": cfg["compact_suggest_pct"],
            "crit_pct": cfg["crit_pct"],
        },
    }


def _build_scores_and_tips(
    *,
    system_tokens,
    mcp_tools_tokens,
    skills_tokens,
    files_tokens,
    tool_output_tokens,
    chat_tokens,
    cached_tokens,
    context_limit,
    has_cache_markers=False,
    volatile_system=False,
    limit_source="default",
    model_max_context=None,
    exceeds_model_window=False,
    thresholds=None,
):
    th = thresholds if isinstance(thresholds, dict) else {}
    warn_pct = th.get("warn_pct", DEFAULT_WARN_PCT)
    compact_suggest_pct = th.get("compact_suggest_pct", DEFAULT_COMPACT_SUGGEST_PCT)
    crit_pct = th.get("crit_pct", DEFAULT_CRIT_PCT)
    normalized_thresholds = {
        "warn_pct": warn_pct,
        "compact_suggest_pct": compact_suggest_pct,
        "crit_pct": crit_pct,
    }

    total_tokens = (
        system_tokens
        + mcp_tools_tokens
        + skills_tokens
        + files_tokens
        + tool_output_tokens
        + chat_tokens
    )
    clamped_cached = min(cached_tokens, total_tokens) if total_tokens > 0 else 0
    utilization_pct = round((total_tokens / max(1, context_limit)) * 100.0, 1) if total_tokens > 0 else 0.0

    # Cache score (0-100)
    if total_tokens == 0:
        cache_score = 100
    elif clamped_cached > 0:
        hit_ratio = clamped_cached / float(total_tokens)
        score = hit_ratio * 100.0
        if volatile_system:
            score -= 10.0
        cache_score = int(round(max(0.0, min(100.0, score))))
    else:
        stable_prefix = system_tokens + mcp_tools_tokens + skills_tokens
        stable_ratio = stable_prefix / float(total_tokens)
        if has_cache_markers:
            score = 55.0 + stable_ratio * 35.0
        else:
            score = 35.0 + stable_ratio * 35.0
            if total_tokens >= 8000:
                score -= 15.0
        if volatile_system:
            score -= 25.0
        cache_score = int(round(max(0.0, min(100.0, score))))

    # Leanness score (0-100)
    if total_tokens == 0:
        leanness_score = 100
    else:
        score = 100.0
        if utilization_pct > 50.0:
            score -= min(35.0, (utilization_pct - 50.0) * 0.85)
        tool_out_ratio = tool_output_tokens / float(total_tokens)
        if tool_out_ratio > 0.30 and tool_output_tokens > 1000:
            score -= min(30.0, (tool_out_ratio - 0.30) * 65.0)
        mcp_ratio = mcp_tools_tokens / float(total_tokens)
        if (mcp_ratio > 0.20 and mcp_tools_tokens > 1500) or mcp_tools_tokens > 8000:
            score -= min(25.0, max(0.0, mcp_ratio - 0.15) * 55.0 + (10.0 if mcp_tools_tokens > 8000 else 0.0))
        static_overhead = system_tokens + skills_tokens
        static_ratio = static_overhead / float(total_tokens)
        if static_ratio > 0.35 and static_overhead > 3000:
            score -= min(20.0, (static_ratio - 0.35) * 45.0)
        if files_tokens > 24000:
            score -= min(20.0, (files_tokens - 24000) / 3000.0)
        leanness_score = int(round(max(0.0, min(100.0, score))))

    # Actionable optimization tips
    tips = []
    if exceeds_model_window and model_max_context is not None:
        tips.append(
            f"Configured context limit ({context_limit:,}) exceeds known model window ({model_max_context:,}); keeping user setting as requested."
        )
    if total_tokens > 0:
        if volatile_system:
            tips.append("Move timestamps or per-request IDs out of the system prompt to preserve prompt-cache prefix hits.")
        if clamped_cached == 0 and total_tokens >= 4000 and not has_cache_markers:
            tips.append("Enable prompt caching (cache_control / stable prefix) on system prompt and tool definitions.")
        elif cache_score < 50:
            tips.append("Low cache efficiency: keep static system/MCP/skills blocks strictly ahead of volatile chat turns.")
        if tool_output_tokens > 2000 and (tool_output_tokens / float(total_tokens)) >= 0.30:
            tips.append("Tool outputs account for a large share of context; summarize or truncate verbose logs before chaining.")
        if mcp_tools_tokens > 4000 or (mcp_tools_tokens / float(total_tokens)) >= 0.25:
            tips.append("Trim unused MCP tool schemas or route through lazy/focused tool subsets to shrink per-turn overhead.")
        if skills_tokens > 4000:
            tips.append("Load only task-relevant SKILL.md modules instead of injecting every skill definition up front.")
        if files_tokens > 16000:
            tips.append("Replace raw file dumps with Avalon structured handoffs (gave/withheld) or targeted line excerpts.")
        if chat_tokens > 32000:
            tips.append("Compact older conversation turns into a concise checkpoint summary to keep latency and cost low.")
        if utilization_pct >= float(crit_pct):
            tips.append(
                f"Context window is at {utilization_pct:.1f}% capacity (critical threshold {crit_pct}%); compact immediately before the next turn."
            )
        elif utilization_pct >= float(compact_suggest_pct):
            tips.append(
                f"Context window is at {utilization_pct:.1f}% capacity (compaction threshold {compact_suggest_pct}%); schedule compaction before the next heavy turn."
            )
        elif utilization_pct >= float(warn_pct):
            tips.append(
                f"Context window is at {utilization_pct:.1f}% capacity (warning threshold {warn_pct}%); monitor growth and prepare compaction."
            )
    if not tips:
        tips.append("Context is lean and well-structured; no immediate compaction needed.")

    segment_values = {
        "system_tokens": system_tokens,
        "mcp_tools_tokens": mcp_tools_tokens,
        "skills_tokens": skills_tokens,
        "files_tokens": files_tokens,
        "tool_output_tokens": tool_output_tokens,
        "chat_tokens": chat_tokens,
    }
    segments = []
    for key, label in SEGMENT_LABELS:
        val = segment_values[key]
        pct = round((val / float(total_tokens)) * 100.0, 1) if total_tokens > 0 else 0.0
        segments.append({"key": key, "label": label, "tokens": val, "pct": pct})

    return {
        "system_tokens": system_tokens,
        "mcp_tools_tokens": mcp_tools_tokens,
        "skills_tokens": skills_tokens,
        "files_tokens": files_tokens,
        "tool_output_tokens": tool_output_tokens,
        "chat_tokens": chat_tokens,
        "cached_tokens": clamped_cached,
        "total_tokens": total_tokens,
        "context_limit": context_limit,
        "limit_source": limit_source,
        "model_max_context": model_max_context,
        "exceeds_model_window": bool(exceeds_model_window),
        "thresholds": normalized_thresholds,
        "utilization_pct": utilization_pct,
        "cache_score": cache_score,
        "leanness_score": leanness_score,
        "segments": segments,
        "tips": tips,
    }


def analyze_payload(payload, *, state_dir=None, settings=None, gateway_windows=None, _resolved=None):
    """Analyze any LLM request, roundtable, handoff, or custom context payload."""
    if not isinstance(payload, dict):
        raise Fault(400, "上下文分析负载须为 JSON 对象")

    if isinstance(_resolved, dict):
        resolved = _resolved
    else:
        raw_explicit = payload.get("context_limit")
        if raw_explicit is None:
            raw_explicit = payload.get("max_context_tokens")
        resolved = resolve_context_limit(
            state_dir=state_dir,
            settings=settings,
            explicit_limit=raw_explicit,
            model=payload.get("model"),
            alias=payload.get("alias") or payload.get("route"),
            gateway_windows=gateway_windows,
        )
    context_limit = resolved["context_limit"]

    system_tokens = 0
    mcp_tools_tokens = 0
    skills_tokens = 0
    files_tokens = 0
    tool_output_tokens = 0
    chat_tokens = 0
    cached_tokens = 0
    has_cache_markers = False
    volatile_system = False

    # 1. Explicit numeric overrides (if caller supplies precomputed counts)
    for field, target in (
        ("system_tokens", "system"),
        ("mcp_tools_tokens", "mcp"),
        ("skills_tokens", "skills"),
        ("files_tokens", "files"),
        ("tool_output_tokens", "tool_out"),
        ("chat_tokens", "chat"),
        ("cached_tokens", "cached"),
    ):
        val = _nonneg_int(payload.get(field))
        if val is not None:
            if target == "system":
                system_tokens += val
            elif target == "mcp":
                mcp_tools_tokens += val
            elif target == "skills":
                skills_tokens += val
            elif target == "files":
                files_tokens += val
            elif target == "tool_out":
                tool_output_tokens += val
            elif target == "chat":
                chat_tokens += val
            elif target == "cached":
                cached_tokens += val

    # Usage dict (OpenAI / Anthropic / Gateway format)
    usage = payload.get("usage")
    if isinstance(usage, dict):
        for k in ("cached_tokens", "cache_read_input_tokens", "cached_content_token_count"):
            v = _nonneg_int(usage.get(k))
            if v:
                cached_tokens += v
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict):
            v = _nonneg_int(details.get("cached_tokens"))
            if v:
                cached_tokens += v

    # 2. System / instructions fields (OpenAI Responses, Anthropic, Gemini, Roundtable)
    for sys_key in ("system", "instructions", "systemInstruction", "system_instruction", "system_text"):
        val = payload.get(sys_key)
        if val is None:
            continue
        if isinstance(val, list):
            for block in val:
                if isinstance(block, dict) and block.get("cache_control"):
                    has_cache_markers = True
                s_tok, sk_tok, vol = _split_system_and_skills(_flatten_text(block))
                system_tokens += s_tok
                skills_tokens += sk_tok
                volatile_system = volatile_system or vol
                if isinstance(block, dict) and block.get("cache_control"):
                    cached_tokens += s_tok + sk_tok
        else:
            s_tok, sk_tok, vol = _split_system_and_skills(_flatten_text(val))
            system_tokens += s_tok
            skills_tokens += sk_tok
            volatile_system = volatile_system or vol

    # 3. Tools / MCP schemas
    for tools_key in ("tools", "mcp_tools", "functions", "mcp_tools_text"):
        val = payload.get(tools_key)
        if val is None:
            continue
        if isinstance(val, list):
            for item in val:
                tok = estimate_tokens(item)
                mcp_tools_tokens += tok
                if isinstance(item, dict) and item.get("cache_control"):
                    has_cache_markers = True
                    cached_tokens += tok
        else:
            mcp_tools_tokens += estimate_tokens(val)

    # 4. Skills
    for sk_key in ("skills", "skills_text"):
        val = payload.get(sk_key)
        if val is not None:
            skills_tokens += estimate_tokens(val)

    # 5. Files / materials / project_memory / structured handoff gave/withheld
    for f_key in ("files", "attachments", "materials", "documents", "project_memory", "files_text"):
        val = payload.get(f_key)
        if val is not None:
            files_tokens += estimate_tokens(val)

    if isinstance(payload.get("gave"), list):
        for item in payload["gave"]:
            kind = str(item.get("kind") or "").lower() if isinstance(item, dict) else ""
            tok = estimate_tokens(item)
            if kind in {"verification", "commands"}:
                tool_output_tokens += tok
            else:
                files_tokens += tok
    if isinstance(payload.get("withheld"), list):
        system_tokens += estimate_tokens(payload["withheld"])

    # 6. Explicit tool outputs / verifications
    for out_key in ("tool_outputs", "verifications", "tool_output_text"):
        val = payload.get(out_key)
        if val is not None:
            tool_output_tokens += estimate_tokens(val)

    # 7. Messages / input / contents / turns
    msgs = payload.get("messages")
    if isinstance(msgs, list):
        for msg in msgs:
            if not isinstance(msg, dict):
                chat_tokens += estimate_tokens(msg)
                continue
            role = str(msg.get("role") or "user").lower()
            content = msg.get("content")
            if msg.get("cache_control"):
                has_cache_markers = True

            if role in {"system", "developer"}:
                s_tok, sk_tok, vol = _split_system_and_skills(_flatten_text(content))
                system_tokens += s_tok
                skills_tokens += sk_tok
                volatile_system = volatile_system or vol
                if msg.get("cache_control"):
                    cached_tokens += s_tok + sk_tok
                continue

            if role in {"tool", "function"}:
                tool_output_tokens += estimate_tokens(content)
                continue

            # Tool calls attached to assistant messages
            if msg.get("tool_calls"):
                tool_output_tokens += estimate_tokens(msg["tool_calls"])
            if msg.get("function_call"):
                tool_output_tokens += estimate_tokens(msg["function_call"])

            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        chat_tokens += estimate_tokens(block)
                        continue
                    btype = str(block.get("type") or "").lower()
                    block_cached = bool(block.get("cache_control"))
                    if block_cached:
                        has_cache_markers = True
                    if btype in {"tool_result", "tool_output", "function_response", "tool_use", "function_call"}:
                        tok = estimate_tokens(block)
                        tool_output_tokens += tok
                        if block_cached:
                            cached_tokens += tok
                    elif btype in {"document", "file", "input_file"}:
                        tok = estimate_tokens(block)
                        files_tokens += tok
                        if block_cached:
                            cached_tokens += tok
                    else:
                        f_tok, c_tok = _split_files_and_chat(_flatten_text(block))
                        files_tokens += f_tok
                        chat_tokens += c_tok
                        if block_cached:
                            cached_tokens += f_tok + c_tok
            else:
                f_tok, c_tok = _split_files_and_chat(_flatten_text(content))
                files_tokens += f_tok
                chat_tokens += c_tok
                if msg.get("cache_control"):
                    cached_tokens += f_tok + c_tok

    # Gemini contents
    contents = payload.get("contents")
    if isinstance(contents, list):
        for entry in contents:
            if not isinstance(entry, dict):
                chat_tokens += estimate_tokens(entry)
                continue
            parts = entry.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict) and ("functionResponse" in part or "functionCall" in part):
                        tool_output_tokens += estimate_tokens(part)
                    elif isinstance(part, dict) and ("fileData" in part or "inlineData" in part):
                        files_tokens += estimate_tokens(part)
                    else:
                        f_tok, c_tok = _split_files_and_chat(_flatten_text(part))
                        files_tokens += f_tok
                        chat_tokens += c_tok
            else:
                chat_tokens += estimate_tokens(entry)

    # OpenAI Responses `input`
    inp = payload.get("input")
    if isinstance(inp, str):
        f_tok, c_tok = _split_files_and_chat(inp)
        files_tokens += f_tok
        chat_tokens += c_tok
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, dict):
                itype = str(item.get("type") or "").lower()
                if itype in {"function_call_output", "tool_output", "function_call"}:
                    tool_output_tokens += estimate_tokens(item)
                else:
                    f_tok, c_tok = _split_files_and_chat(_flatten_text(item))
                    files_tokens += f_tok
                    chat_tokens += c_tok
            else:
                chat_tokens += estimate_tokens(item)

    # Roundtable turns & topic / handoff goal & next_steps / generic chat_text or text
    if isinstance(payload.get("topic"), str) and payload["topic"].strip():
        system_tokens += estimate_tokens(payload["topic"])
    if isinstance(payload.get("goal"), str) and payload["goal"].strip():
        system_tokens += estimate_tokens(payload["goal"])
    if isinstance(payload.get("turns"), list):
        for turn in payload["turns"]:
            if isinstance(turn, dict) and str(turn.get("stance") or "").lower() == "verification":
                tool_output_tokens += estimate_tokens(turn.get("text") or turn)
            else:
                chat_tokens += estimate_tokens(turn.get("text") if isinstance(turn, dict) else turn)
    if isinstance(payload.get("next_steps"), list):
        chat_tokens += estimate_tokens(payload["next_steps"])
    for c_key in ("chat_text", "text", "prompt"):
        val = payload.get(c_key)
        if isinstance(val, str) and val.strip():
            f_tok, c_tok = _split_files_and_chat(val)
            files_tokens += f_tok
            chat_tokens += c_tok

    return _build_scores_and_tips(
        system_tokens=system_tokens,
        mcp_tools_tokens=mcp_tools_tokens,
        skills_tokens=skills_tokens,
        files_tokens=files_tokens,
        tool_output_tokens=tool_output_tokens,
        chat_tokens=chat_tokens,
        cached_tokens=cached_tokens,
        context_limit=context_limit,
        has_cache_markers=has_cache_markers,
        volatile_system=volatile_system,
        limit_source=resolved["limit_source"],
        model_max_context=resolved["model_max_context"],
        exceeds_model_window=resolved["exceeds_model_window"],
        thresholds=resolved["thresholds"],
    )


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _summarize_roundtables(store, *, resolved=None):
    results = []
    with closing(store._connect()) as conn:
        if not _table_exists(conn, "roundtables"):
            return results
        has_verif = _table_exists(conn, "roundtable_verifications")
        rows = conn.execute(
            """
            SELECT id, topic, status, materials_json, round_number, updated_at
            FROM roundtables
            WHERE status IN ('open', 'paused', 'converged')
            ORDER BY updated_at DESC
            LIMIT 32
            """
        ).fetchall()
        for row in rows:
            turns = conn.execute(
                "SELECT stance, text FROM roundtable_turns WHERE roundtable_id=? ORDER BY seq",
                (row["id"],),
            ).fetchall()
            verifs = []
            if has_verif:
                verifs = conn.execute(
                    "SELECT command, summary, stdout_excerpt FROM roundtable_verifications WHERE roundtable_id=?",
                    (row["id"],),
                ).fetchall()
            try:
                materials = json.loads(row["materials_json"] or "[]")
            except ValueError:
                materials = []
            anatomy = analyze_payload(
                {
                    "topic": row["topic"],
                    "materials": materials,
                    "turns": [{"stance": t["stance"], "text": t["text"]} for t in turns],
                    "verifications": [
                        {"command": v["command"], "summary": v["summary"], "stdout": v["stdout_excerpt"]}
                        for v in verifs
                    ],
                },
                _resolved=resolved,
            )
            results.append({
                "id": row["id"],
                "kind": "roundtable",
                "status": row["status"],
                "round_number": int(row["round_number"] or 1),
                "turn_count": len(turns),
                "updated_at": row["updated_at"],
                **anatomy,
            })
    return results


def _summarize_handoffs(store, *, resolved=None):
    results = []
    with closing(store._connect()) as conn:
        if not _table_exists(conn, "structured_handoffs"):
            return results
        rows = conn.execute(
            """
            SELECT id, project, status, goal, gave_json, withheld_json, next_steps_json, updated_at
            FROM structured_handoffs
            WHERE archived = 0 AND status IN ('open', 'taken', 'blocked')
            ORDER BY updated_at DESC
            LIMIT 32
            """
        ).fetchall()
        for row in rows:
            def _load_list(raw):
                try:
                    val = json.loads(raw or "[]")
                    return val if isinstance(val, list) else []
                except ValueError:
                    return []

            anatomy = analyze_payload(
                {
                    "goal": row["goal"],
                    "gave": _load_list(row["gave_json"]),
                    "withheld": _load_list(row["withheld_json"]),
                    "next_steps": _load_list(row["next_steps_json"]),
                },
                _resolved=resolved,
            )
            results.append({
                "id": row["id"],
                "kind": "handoff",
                "project": row["project"],
                "status": row["status"],
                "updated_at": row["updated_at"],
                **anatomy,
            })
    return results


def _summarize_gateway_recent(state):
    state = Path(state)
    db_candidates = []
    primary = state / "gateway-usage.sqlite"
    if primary.is_file() and not primary.is_symlink():
        db_candidates.append(primary)
    gw_cfg = state / "model-profiles" / "gateway.json"
    if gw_cfg.is_file() and not gw_cfg.is_symlink():
        try:
            cfg = json.loads(gw_cfg.read_text(encoding="utf-8"))
            usage_db = cfg.get("usage_db") if isinstance(cfg, dict) else None
            if isinstance(usage_db, str) and usage_db.strip():
                p = Path(usage_db)
                if not p.is_absolute():
                    p = state.parent / p
                if p.is_file() and not p.is_symlink() and p.resolve() not in {c.resolve() for c in db_candidates}:
                    db_candidates.append(p)
        except (OSError, ValueError):
            pass

    total_reqs = 0
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0
    ttft_values = []
    recent_samples = []

    for db_path in db_candidates:
        try:
            with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)) as conn:
                conn.row_factory = sqlite3.Row
                if not _table_exists(conn, "requests"):
                    continue
                req_cols = {r[1] for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
                has_ttft = "ttft_ms" in req_cols
                ttft_sel = ", ttft_ms" if has_ttft else ""
                rows = conn.execute(
                    f"""
                    SELECT timestamp, alias, model, agent, status,
                           prompt_tokens, completion_tokens, cached_tokens{ttft_sel}
                    FROM requests
                    ORDER BY id DESC
                    LIMIT 25
                    """
                ).fetchall()
        except sqlite3.Error:
            continue
        for r in rows:
            p = max(0, int(r["prompt_tokens"] or 0))
            c = max(0, int(r["completion_tokens"] or 0))
            ca = max(0, min(p, int(r["cached_tokens"] or 0)))
            raw_ttft = r["ttft_ms"] if has_ttft else None
            ttft_val = None
            if raw_ttft is not None and not isinstance(raw_ttft, bool):
                try:
                    num = float(raw_ttft)
                    if math.isfinite(num) and num > 0.0:
                        ttft_val = round(num, 1)
                        ttft_values.append(num)
                except (TypeError, ValueError):
                    ttft_val = None
            total_reqs += 1
            prompt_tokens += p
            completion_tokens += c
            cached_tokens += ca
            sample = {
                "timestamp": r["timestamp"],
                "alias": r["alias"],
                "model": r["model"],
                "agent": r["agent"],
                "status": int(r["status"] or 0),
                "prompt_tokens": p,
                "completion_tokens": c,
                "cached_tokens": ca,
                "cache_hit_pct": round((ca / float(p)) * 100.0, 1) if p > 0 else 0.0,
                "ttft_ms": ttft_val,
            }
            recent_samples.append(sample)

    avg_prompt = int(round(prompt_tokens / float(total_reqs))) if total_reqs else 0
    cache_hit_pct = round((cached_tokens / float(prompt_tokens)) * 100.0, 1) if prompt_tokens > 0 else 0.0
    avg_ttft_ms = round(sum(ttft_values) / float(len(ttft_values)), 1) if ttft_values else None
    return {
        "request_count": total_reqs,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "avg_prompt_tokens": avg_prompt,
        "cache_hit_pct": cache_hit_pct,
        "avg_ttft_ms": avg_ttft_ms,
        "samples": recent_samples[:10],
    }


def _summarize_thread(store, thread_id: str, *, resolved=None):
    """Compute context anatomy strictly scoped to a single discussion thread."""
    tid = str(thread_id or "").strip()
    if not tid or len(tid) > 128:
        return None
    with closing(store._connect()) as conn:
        if not _table_exists(conn, "threads"):
            return None
        trow = conn.execute(
            "SELECT id, title, scope, actor, created_at, updated_at FROM threads WHERE id=?",
            (tid,),
        ).fetchone()
        if trow is None:
            return None
        msg_rows = conn.execute(
            "SELECT actor, target, kind, text, details, at FROM messages WHERE thread_id=? ORDER BY rowid ASC LIMIT 400",
            (tid,),
        ).fetchall()
        task_rows = conn.execute(
            "SELECT goal, hint, context, acceptance, action, status FROM tasks WHERE thread_id=? ORDER BY rowid ASC LIMIT 128",
            (tid,),
        ).fetchall()

    payload_msgs = []
    tool_outputs = []
    for m in msg_rows:
        kind = str(m["kind"] or "chat").lower()
        text = str(m["text"] or "")
        role = "user" if m["actor"] == store.owner_id else "assistant"
        if kind in {"succeeded", "failed", "verified", "disputed"}:
            role = "tool"
        payload_msgs.append({"role": role, "content": text})
        raw_det = m["details"] or ""
        if raw_det and raw_det != "{}":
            try:
                det = json.loads(raw_det)
            except ValueError:
                det = None
            if isinstance(det, dict):
                artifact_body = det.get("artifact_body") or det.get("verification")
                if artifact_body:
                    tool_outputs.append(artifact_body)

    for t in task_rows:
        parts = [t["goal"] or "", t["context"] or "", t["acceptance"] or ""]
        combined = "\n".join(p for p in parts if p)
        if combined:
            payload_msgs.append({"role": "user", "content": combined})

    anatomy = analyze_payload(
        {
            "topic": trow["title"] or "",
            "messages": payload_msgs,
            "tool_outputs": tool_outputs if tool_outputs else None,
        },
        _resolved=resolved,
    )
    return {
        "id": trow["id"],
        "kind": "thread",
        "title": trow["title"],
        "scope": trow["scope"],
        "message_count": len(msg_rows),
        "task_count": len(task_rows),
        "updated_at": trow["updated_at"],
        **anatomy,
    }


def summarize_workspace(
    server,
    *,
    thread_id: str | None = None,
    model: str | None = None,
    alias: str | None = None,
    context_limit: int | None = None,
):
    """Build the live GET /api/context-anatomy snapshot (thread-scoped when `thread_id` is given)."""
    settings = load_context_settings(server.state)
    gateway_windows = load_gateway_model_windows(server.state)
    gateway_recent = _summarize_gateway_recent(server.state)

    resolved = resolve_context_limit(
        state_dir=server.state,
        settings=settings,
        explicit_limit=context_limit,
        model=model,
        alias=alias,
        gateway_windows=gateway_windows,
    )
    # When caller didn't pass explicit model/alias, infer model window from the latest gateway request
    # so the live telemetry popover can warn when a custom limit exceeds the active model's real window.
    if (
        not (model and str(model).strip())
        and not (alias and str(alias).strip())
        and resolved["model_max_context"] is None
        and gateway_recent["samples"]
    ):
        latest = gateway_recent["samples"][0]
        inferred_max = resolve_model_max_context(
            model=latest.get("model"),
            alias=latest.get("alias"),
            state_dir=server.state,
            gateway_windows=gateway_windows,
        )
        if inferred_max is not None:
            resolved = dict(resolved)
            resolved["model_max_context"] = inferred_max
            resolved["exceeds_model_window"] = bool(resolved["context_limit"] > inferred_max)

    clean_tid = str(thread_id or "").strip() if thread_id is not None else ""
    if clean_tid:
        thread_item = _summarize_thread(server.store, clean_tid, resolved=resolved)
        if thread_item is None:
            raise Fault(404, "找不到指定的讨论帖")
        overall = _build_scores_and_tips(
            system_tokens=thread_item["system_tokens"],
            mcp_tools_tokens=thread_item["mcp_tools_tokens"],
            skills_tokens=thread_item["skills_tokens"],
            files_tokens=thread_item["files_tokens"],
            tool_output_tokens=thread_item["tool_output_tokens"],
            chat_tokens=thread_item["chat_tokens"],
            cached_tokens=gateway_recent["cached_tokens"],
            context_limit=resolved["context_limit"],
            limit_source=resolved["limit_source"],
            model_max_context=resolved["model_max_context"],
            exceeds_model_window=resolved["exceeds_model_window"],
            thresholds=resolved["thresholds"],
        )
        return {
            "updated_at": _utc_now(),
            "scope": "thread",
            "thread_id": clean_tid,
            **overall,
            "sources": {
                "thread_messages": thread_item["message_count"],
                "thread_tasks": thread_item["task_count"],
                "active_roundtables": 0,
                "active_handoffs": 0,
                "recent_gateway_requests": gateway_recent["request_count"],
            },
            "thread": thread_item,
            "roundtables": [],
            "handoffs": [],
            "gateway_recent": gateway_recent,
        }

    roundtables = _summarize_roundtables(server.store, resolved=resolved)
    handoffs = _summarize_handoffs(server.store, resolved=resolved)

    system_tokens = sum(x["system_tokens"] for x in roundtables) + sum(x["system_tokens"] for x in handoffs)
    mcp_tools_tokens = sum(x["mcp_tools_tokens"] for x in roundtables) + sum(x["mcp_tools_tokens"] for x in handoffs)
    skills_tokens = sum(x["skills_tokens"] for x in roundtables) + sum(x["skills_tokens"] for x in handoffs)
    files_tokens = sum(x["files_tokens"] for x in roundtables) + sum(x["files_tokens"] for x in handoffs)
    tool_output_tokens = sum(x["tool_output_tokens"] for x in roundtables) + sum(x["tool_output_tokens"] for x in handoffs)
    chat_tokens = sum(x["chat_tokens"] for x in roundtables) + sum(x["chat_tokens"] for x in handoffs)
    cached_tokens = gateway_recent["cached_tokens"]

    # If no active roundtables/handoffs yet but gateway has recent prompt telemetry, reflect average prompt scale.
    if (system_tokens + mcp_tools_tokens + skills_tokens + files_tokens + tool_output_tokens + chat_tokens) == 0 and gateway_recent["prompt_tokens"] > 0:
        chat_tokens = gateway_recent["prompt_tokens"]

    overall = _build_scores_and_tips(
        system_tokens=system_tokens,
        mcp_tools_tokens=mcp_tools_tokens,
        skills_tokens=skills_tokens,
        files_tokens=files_tokens,
        tool_output_tokens=tool_output_tokens,
        chat_tokens=chat_tokens,
        cached_tokens=cached_tokens,
        context_limit=resolved["context_limit"],
        limit_source=resolved["limit_source"],
        model_max_context=resolved["model_max_context"],
        exceeds_model_window=resolved["exceeds_model_window"],
        thresholds=resolved["thresholds"],
    )

    return {
        "updated_at": _utc_now(),
        "scope": "workspace",
        "thread_id": None,
        **overall,
        "sources": {
            "active_roundtables": len(roundtables),
            "active_handoffs": len(handoffs),
            "recent_gateway_requests": gateway_recent["request_count"],
        },
        "roundtables": roundtables,
        "handoffs": handoffs,
        "gateway_recent": gateway_recent,
    }


def _extract_state_dir(state_dir_or_server):
    if hasattr(state_dir_or_server, "state"):
        return state_dir_or_server.state
    return state_dir_or_server


def handle_settings_get(state_dir_or_server) -> dict:
    """Return persisted context settings plus built-in and gateway real context window maps."""
    state_dir = _extract_state_dir(state_dir_or_server)
    return {
        "ok": True,
        "settings": load_context_settings(state_dir),
        "model_windows": dict(KNOWN_MODEL_WINDOWS),
        "gateway_windows": load_gateway_model_windows(state_dir),
    }


def handle_settings_put(state_dir_or_server, payload, *, event_bus=None) -> dict:
    """Validate, persist context settings, and publish owner-only `context.updated` SSE event."""
    state_dir = _extract_state_dir(state_dir_or_server)
    bus = event_bus
    if bus is None and hasattr(state_dir_or_server, "event_bus"):
        bus = getattr(state_dir_or_server, "event_bus", None)
    saved = save_context_settings(state_dir, payload)
    if bus is not None and hasattr(bus, "publish"):
        try:
            bus.publish("context.updated", {"settings": saved}, owner_only=True)
        except Exception:
            pass
    return {
        "ok": True,
        "settings": saved,
        "model_windows": dict(KNOWN_MODEL_WINDOWS),
        "gateway_windows": load_gateway_model_windows(state_dir),
    }


def _parse_safe_query_name(params, key):
    raw = (params.get(key) or [None])[0]
    if raw is None:
        return None
    val = str(raw).strip()
    if not val:
        return None
    if len(val) > 128 or any(ch in val for ch in ("\x00", "\r", "\n", "..", "\\")):
        raise Fault(400, f"{key} 参数格式无效")
    return val


def handle(server, actor, method, path, data, query="", *, event_bus=None):
    """Dispatch owner-only /api/context-anatomy* HTTP endpoints."""
    server.store.check_access(actor)
    if server.worker_only or actor != server.store.owner_id:
        raise Fault(403, "上下文窗口剖析仅面向本机机主")

    if path == "/api/context-anatomy":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询上下文窗口剖析")
        params = parse_qs(query or "", keep_blank_values=False)
        thread_id = (params.get("thread_id") or [None])[0]
        if thread_id is not None:
            thread_id = str(thread_id).strip()
            if len(thread_id) > 128 or any(ch in thread_id for ch in ("\x00", "\r", "\n", "..", "/", "\\")):
                raise Fault(400, "thread_id 参数格式无效")
        model = _parse_safe_query_name(params, "model")
        alias = _parse_safe_query_name(params, "alias")
        explicit_limit = None
        raw_limit = (params.get("context_limit") or [None])[0]
        if raw_limit is not None and str(raw_limit).strip():
            try:
                parsed_lim = int(str(raw_limit).strip())
            except ValueError:
                raise Fault(400, "context_limit 参数须为正整数") from None
            if parsed_lim <= 0:
                raise Fault(400, "context_limit 参数须为正整数")
            explicit_limit = parsed_lim
        return summarize_workspace(
            server,
            thread_id=thread_id or None,
            model=model,
            alias=alias,
            context_limit=explicit_limit,
        )

    if path == "/api/context-anatomy/analyze":
        if method != "POST":
            raise Fault(405, "仅支持 POST 分析上下文负载")
        return analyze_payload(data, state_dir=server.state)

    if path == "/api/context-anatomy/settings":
        if method == "GET":
            return handle_settings_get(server.state)
        if method in {"PUT", "POST"}:
            bus = event_bus if event_bus is not None else getattr(server, "event_bus", None)
            return handle_settings_put(server.state, data, event_bus=bus)
        raise Fault(405, "仅支持 GET / PUT / POST 读写上下文上限配置")

    raise Fault(404, "找不到该上下文剖析接口路径")
