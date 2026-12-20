"""Full Linked Subscription Allowances Engine for Avalon / RelayDesk.

Combines three zero-credential-leakage telemetry layers:
1. Passive local model gateway response header ingestion (Anthropic, OpenAI,
   Codex, generic ``x-ratelimit-*`` and ``retry-after`` headers).
2. Read-only local CLI & provider presence probes + gateway SQLite usage ledger
   (``.relay/gateway-usage.sqlite``) computing sliding 5h & 7d consumption,
   reset countdowns, and burn-rate pace deltas.
3. Custom owner plan caps, alert thresholds, and local scan toggle
   (``local_scan_enabled``, default ``True``) stored atomically in
   ``.relay/allowances.json`` (default 80% warning / 95% critical).

Privacy & local read-only telemetry disclosure:
- When ``local_scan_enabled`` is ``True``, local CLI log/database readers open
  files strictly read-only on this machine and extract ONLY pure numeric counters
  (token counts, request counts, estimated cost, rate-limit percentages) and
  reset/update timestamps.
- NEVER mutates local login state, NEVER transmits telemetry over any network,
  and NEVER reads, stores, or exposes tokens, cookies, emails, API keys, raw
  home paths, prompts, or conversation message bodies.
- Setting ``local_scan_enabled`` to ``False`` in ``.relay/allowances.json`` (or
  via ``POST /api/allowances/settings``) completely skips local CLI presence
  probing and local file/SQLite scanning, relying solely on passive gateway
  headers, the gateway SQLite ledger, and custom owner plans.
"""
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time

from . import fs_compat
from .fs_compat import atomic_replace, ensure_private_dir
from .public_text import PRIVATE_MATERIAL
from .store import Fault


def _macos_extra_search_dirs(home=None):
    if sys.platform != "darwin":
        return []
    fn = getattr(fs_compat, "macos_extra_search_dirs", None)
    if callable(fn):
        return [str(p) for p in fn(home=home)]
    base_home = Path(home) if home is not None else Path.home()
    candidates = [
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
        Path("/usr/local/sbin"),
        base_home / ".local" / "bin",
        base_home / ".cargo" / "bin",
        base_home / ".npm-global" / "bin",
        base_home / ".bun" / "bin",
        Path("/Applications/Cursor.app/Contents/Resources/app/bin"),
        Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin"),
        Path("/Applications/Windsurf.app/Contents/Resources/app/bin"),
    ]
    return [str(d) for d in candidates if d.is_dir()]


def _which_with_macos_path(name, *, env=None, home=None):
    fn = getattr(fs_compat, "which_cross_platform", None)
    if callable(fn):
        return fn(name, env=env)
    base_path = (env.get("PATH", "") if isinstance(env, dict) else os.environ.get("PATH", "")) or ""
    if sys.platform == "darwin":
        extra = _macos_extra_search_dirs(home=home)
        if extra:
            parts = [p for p in base_path.split(os.pathsep) if p]
            seen = set(parts)
            for d in extra:
                if d not in seen:
                    parts.append(d)
                    seen.add(d)
            return shutil.which(name, path=os.pathsep.join(parts))
    return shutil.which(name, path=base_path if env is not None else None)


DEFAULT_WARNING_PCT = 80
DEFAULT_CRITICAL_PCT = 95

WINDOW_SECONDS = {
    "5h": 5 * 3600,
    "7d": 7 * 86400,
    "monthly": 30 * 86400,
}

VALID_UNITS = frozenset({"tokens", "usd", "requests", "pct"})
VALID_CATEGORIES = frozenset({"coding", "personal", "api", "cloud"})
VALID_WINDOW_LABELS = frozenset({"5h", "7d", "monthly"})
SUB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)", re.IGNORECASE)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:secret|password|cookie|authorization|api[_-]?key|email|private[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token)"
)

BUILTIN_SUBSCRIPTIONS = (
    {
        "id": "codex",
        "name": "Codex (OpenAI)",
        "provider": "openai",
        "category": "coding",
        "binaries": ("codex",),
        "config_dirs": (".codex",),
        "env_hints": ("OPENAI_API_KEY",),
        "match_keywords": ("codex", "openai", "gpt-", "o1", "o3", "o4"),
    },
    {
        "id": "claude",
        "name": "Claude Code (Anthropic)",
        "provider": "anthropic",
        "category": "coding",
        "binaries": ("claude",),
        "config_dirs": (".claude",),
        "env_hints": ("ANTHROPIC_API_KEY",),
        "match_keywords": ("claude", "anthropic", "sonnet", "opus", "haiku"),
    },
    {
        "id": "antigravity",
        "name": "Antigravity / Gemini",
        "provider": "google",
        "category": "coding",
        "binaries": ("agy", "gemini"),
        "config_dirs": (".gemini",),
        "env_hints": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "match_keywords": ("antigravity", "agy", "gemini", "google"),
    },
    {
        "id": "hermes",
        "name": "Hermes Agent",
        "provider": "hermes",
        "category": "personal",
        "binaries": ("hermes",),
        "config_dirs": (".hermes", ".config/hermes"),
        "env_hints": (),
        "match_keywords": ("hermes",),
    },
    {
        "id": "opencode",
        "name": "OpenCode",
        "provider": "opencode",
        "category": "coding",
        "binaries": ("opencode",),
        "config_dirs": (".config/opencode", ".local/share/opencode"),
        "env_hints": (),
        "match_keywords": ("opencode",),
    },
    {
        "id": "openclaw",
        "name": "OpenClaw",
        "provider": "openclaw",
        "category": "personal",
        "binaries": ("openclaw",),
        "config_dirs": (".openclaw", ".config/openclaw"),
        "env_hints": ("OPENCLAW_HOME",),
        "match_keywords": ("openclaw",),
    },
    {
        "id": "copilot",
        "name": "GitHub Copilot",
        "provider": "github",
        "category": "coding",
        "binaries": ("copilot", "github-copilot-cli"),
        "config_dirs": (".config/github-copilot", ".local/share/gh/extensions/gh-copilot"),
        "env_hints": (),
        "match_keywords": ("copilot", "github"),
    },
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "provider": "deepseek",
        "category": "api",
        "binaries": (),
        "config_dirs": (),
        "env_hints": ("DEEPSEEK_API_KEY",),
        "match_keywords": ("deepseek",),
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "provider": "openrouter",
        "category": "api",
        "binaries": (),
        "config_dirs": (),
        "env_hints": ("OPENROUTER_API_KEY",),
        "match_keywords": ("openrouter",),
    },
    {
        "id": "gemini_cli",
        "name": "Gemini CLI (Google)",
        "provider": "google",
        "category": "coding",
        "binaries": ("gemini",),
        "config_dirs": (".gemini/settings.json", ".config/gemini-cli"),
        "env_hints": (),
        "match_keywords": ("gemini-cli", "gemini_cli"),
    },
    {
        "id": "cursor",
        "name": "Cursor",
        "provider": "cursor",
        "category": "coding",
        "binaries": ("cursor", "cursor-agent"),
        "config_dirs": (".cursor", ".config/Cursor"),
        "env_hints": ("CURSOR_API_KEY",),
        "match_keywords": ("cursor",),
    },
    {
        "id": "windsurf",
        "name": "Windsurf (Codeium)",
        "provider": "windsurf",
        "category": "coding",
        "binaries": ("windsurf",),
        "config_dirs": (".codeium/windsurf", ".windsurf", ".config/Windsurf"),
        "env_hints": ("WINDSURF_API_KEY", "CODEIUM_API_KEY"),
        "match_keywords": ("windsurf", "codeium"),
    },
    {
        "id": "qwen",
        "name": "Qwen / DashScope",
        "provider": "qwen",
        "category": "api",
        "binaries": ("qwen", "qwen-code"),
        "config_dirs": (".qwen", ".config/qwen"),
        "env_hints": ("DASHSCOPE_API_KEY", "QWEN_API_KEY"),
        "match_keywords": ("qwen", "dashscope", "tongyi"),
    },
    {
        "id": "moonshot_kimi",
        "name": "Moonshot / Kimi",
        "provider": "moonshot",
        "category": "api",
        "binaries": ("kimi",),
        "config_dirs": (".kimi", ".config/kimi"),
        "env_hints": ("MOONSHOT_API_KEY", "KIMI_API_KEY"),
        "match_keywords": ("moonshot", "kimi"),
    },
    {
        "id": "zhipu_glm",
        "name": "Zhipu / GLM",
        "provider": "zhipu",
        "category": "api",
        "binaries": (),
        "config_dirs": (".zhipu",),
        "env_hints": ("ZHIPU_API_KEY", "BIGMODEL_API_KEY", "GLM_API_KEY"),
        "match_keywords": ("zhipu", "bigmodel", "glm-"),
    },
    {
        "id": "minimax",
        "name": "MiniMax",
        "provider": "minimax",
        "category": "api",
        "binaries": (),
        "config_dirs": (".minimax",),
        "env_hints": ("MINIMAX_API_KEY",),
        "match_keywords": ("minimax", "abab"),
    },
)

BUILTIN_BY_ID = {spec["id"]: spec for spec in BUILTIN_SUBSCRIPTIONS}
PROVIDER_TO_ID = {
    "openai": "codex",
    "codex": "codex",
    "anthropic": "claude",
    "claude": "claude",
    "google": "antigravity",
    "gemini": "antigravity",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "gemini-cli": "gemini_cli",
    "gemini_cli": "gemini_cli",
    "hermes": "hermes",
    "opencode": "opencode",
    "openclaw": "openclaw",
    "github": "copilot",
    "copilot": "copilot",
    "deepseek": "deepseek",
    "openrouter": "openrouter",
    "cursor": "cursor",
    "windsurf": "windsurf",
    "codeium": "windsurf",
    "qwen": "qwen",
    "dashscope": "qwen",
    "moonshot": "moonshot_kimi",
    "kimi": "moonshot_kimi",
    "moonshot_kimi": "moonshot_kimi",
    "zhipu": "zhipu_glm",
    "bigmodel": "zhipu_glm",
    "glm": "zhipu_glm",
    "zhipu_glm": "zhipu_glm",
    "minimax": "minimax",
}

_ISO_FRAC_RE = re.compile(r"(\.\d{6})\d+")
_MAX_CACHE_FILES = 2048
_MAX_JSONL_SCAN_FILES = 400
_MAX_CODEX_RL_FILES = 24
_CODEX_TAIL_BYTES = 512 * 1024
_MAX_SINGLE_JSONL_BYTES = 64 * 1024 * 1024


def _utc_iso(epoch):
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _parse_iso_epoch(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = _ISO_FRAC_RE.sub(r"\1", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.year <= 1970:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ep = dt.timestamp()
    return ep if ep > 0 else None


def _norm_epoch(raw):
    """Normalize numeric seconds/ms/ns or ISO-8601 strings to float epoch seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return None
        if val > 1e15:  # nanoseconds
            return val / 1e9
        if val > 1e12:  # milliseconds
            return val / 1000.0
        if val > 1e8:  # seconds
            return val
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        num = _parse_float(text)
        if num is not None:
            return _norm_epoch(num)
        return _parse_iso_epoch(text)
    return None


def _sqlite_ro_connect(db_path, *, timeout=1.5):
    """Open an existing non-symlink SQLite database strictly read-only."""
    path = Path(db_path)
    if not path.is_file() or path.is_symlink():
        return None
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
        conn.row_factory = sqlite3.Row
        return conn
    except (OSError, sqlite3.Error, ValueError):
        return None


def _table_columns(conn, table_name):
    try:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        if not has_tbl:
            return set()
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}
    except sqlite3.Error:
        return set()


def _estimate_claude_cost_usd(model, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens):
    m = str(model or "").lower()
    if "opus" in m:
        in_rate, out_rate, cr_rate, cc_rate = 15.0, 75.0, 1.50, 18.75
    elif "haiku" in m:
        in_rate, out_rate, cr_rate, cc_rate = 0.80, 4.00, 0.08, 1.00
    else:
        in_rate, out_rate, cr_rate, cc_rate = 3.00, 15.00, 0.30, 3.75
    return (
        (max(0, input_tokens) * in_rate)
        + (max(0, output_tokens) * out_rate)
        + (max(0, cache_read_tokens) * cr_rate)
        + (max(0, cache_creation_tokens) * cc_rate)
    ) / 1_000_000.0


def _format_tokens_short(count):
    n = max(0, int(count))
    if n >= 1_000_000_000:
        val = n / 1_000_000_000.0
        text = f"{val:.0f}B" if val >= 100 else f"{val:.1f}B"
        return text.replace(".0B", "B")
    if n >= 1_000_000:
        val = n / 1_000_000.0
        text = f"{val:.0f}M" if val >= 100 else f"{val:.1f}M"
        return text.replace(".0M", "M")
    if n >= 1_000:
        val = n / 1_000.0
        text = f"{val:.0f}K" if val >= 100 else f"{val:.1f}K"
        return text.replace(".0K", "K")
    return str(n)


def _format_display_summary(
    *,
    windows,
    used_5h_tokens,
    used_7d_tokens,
    requests_7d,
    conversations_total,
    detected,
):
    label_rank = {"5h": 0, "7d": 1, "monthly": 2}
    active_capped = []
    for w in windows:
        if w.get("expired"):
            continue
        lim = w.get("limit")
        rem = w.get("remaining_pct")
        if lim is not None and lim > 0 and rem is not None:
            used_pct = max(0.0, min(100.0, 100.0 - float(rem)))
            active_capped.append((used_pct, -label_rank.get(w.get("label"), 9), w))
    if active_capped:
        active_capped.sort(reverse=True)
        top_pct, _, top_win = active_capped[0]
        return f"{int(round(top_pct))}% · {top_win['label']}"

    if used_5h_tokens > 0:
        return f"{_format_tokens_short(used_5h_tokens)} · 5h"
    if used_7d_tokens > 0:
        return f"{_format_tokens_short(used_7d_tokens)} · 7d"
    if requests_7d > 0:
        return f"{int(requests_7d)} 次 · 7d"
    if conversations_total > 0:
        return f"{int(conversations_total)} 会话"
    return "已检出" if detected else "未检出"


def _walk_jsonl_files(root_dir, *, max_depth=4, cutoff_mtime=None, max_files=_MAX_JSONL_SCAN_FILES):
    """Bounded non-symlink walk returning newest (mtime_ns, size, Path) entries."""
    root = Path(root_dir)
    if not root.is_dir():
        return []
    found = []
    stack = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if depth < max_depth:
                                stack.append((Path(entry.path), depth + 1))
                        elif entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            if cutoff_mtime is not None and st.st_mtime < cutoff_mtime:
                                continue
                            found.append((st.st_mtime_ns, st.st_size, Path(entry.path)))
                    except OSError:
                        continue
        except OSError:
            continue
    found.sort(key=lambda item: item[0], reverse=True)
    return found[:max_files]


def _safe_int(val):
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, float) and not math.isfinite(val):
        return 0
    try:
        iv = int(val)
        return iv if iv > 0 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _safe_nonneg_float(val):
    parsed = _parse_float(val)
    return parsed if parsed is not None and parsed > 0.0 else 0.0


def _parse_float(raw):
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            val = float(text)
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    return None


def _parse_reset_epoch(raw, now_epoch):
    """Parse ISO-8601, epoch s/ms, Go/OpenAI duration strings, seconds, or HTTP-date."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None

    # Numeric: either relative seconds or Unix timestamp (seconds or milliseconds).
    num = _parse_float(text)
    if num is not None:
        if num <= 0:
            return now_epoch
        if num > 1e12:  # epoch milliseconds
            return num / 1000.0
        if num > 1e9:  # epoch seconds
            return num
        return now_epoch + min(num, 30 * 86400.0)

    # ISO-8601 timestamp
    iso_epoch = _parse_iso_epoch(text)
    if iso_epoch is not None:
        return iso_epoch

    # Duration strings like "6m0s", "1h20m", "500ms", "2d3h"
    parts = DURATION_PART_RE.findall(text)
    if parts and "".join(f"{v}{u}" for v, u in parts).replace(" ", "").lower() == text.replace(" ", "").lower():
        total = 0.0
        for value_str, unit in parts:
            val = float(value_str)
            u = unit.lower()
            if u == "ms":
                total += val / 1000.0
            elif u == "s":
                total += val
            elif u == "m":
                total += val * 60.0
            elif u == "h":
                total += val * 3600.0
            elif u == "d":
                total += val * 86400.0
        return now_epoch + min(total, 30 * 86400.0)

    # HTTP-date fallback
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except (TypeError, ValueError, IndexError):
        pass
    return None


def _canonical_sub_id(provider, alias=None):
    for raw in (provider, alias):
        if not isinstance(raw, str) or not raw.strip():
            continue
        low = raw.strip().lower()
        if low in PROVIDER_TO_ID:
            return PROVIDER_TO_ID[low]
        for spec in BUILTIN_SUBSCRIPTIONS:
            if any(kw in low for kw in spec["match_keywords"]):
                return spec["id"]
    candidate = re.sub(r"[^a-z0-9_-]+", "-", str(provider or alias or "custom").strip().lower()).strip("-_")
    candidate = candidate[:48]
    return candidate if candidate and SUB_ID_RE.fullmatch(candidate) else "custom"


def _atomic_write_json(path, payload):
    target = Path(path)
    ensure_private_dir(target.parent, parents=True, exist_ok=True)
    if os.path.lexists(target) and target.is_symlink():
        raise Fault(400, "拒绝通过符号链接写入额度配置文件")
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".allowances-tmp-", dir=target.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _clean_text(value, label, limit=80):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise Fault(400, f"字段 {label} 无效或过长")
    text = value.strip()
    if PRIVATE_MATERIAL.search(text):
        raise Fault(400, f"字段 {label} 包含敏感信息，拒绝保存")
    return text


def _compute_pace_delta(used, limit, resets_in_s, window_seconds):
    """Compute burn-rate pace delta (%) relative to even burn across the window.

    Positive values mean burning faster than elapsed time (ahead of pace);
    negative values mean burning slower than elapsed time (headroom remaining).
    """
    if limit is None or limit <= 0 or window_seconds <= 0:
        return None
    used_pct = max(0.0, (float(used) / float(limit)) * 100.0)
    clamped_remaining = max(0.0, min(float(window_seconds), float(resets_in_s)))
    elapsed_pct = ((float(window_seconds) - clamped_remaining) / float(window_seconds)) * 100.0
    return round(used_pct - elapsed_pct, 1)


def parse_rate_limit_headers(headers, *, now_epoch=None):
    """Extract only safe numeric rate-limit/reset metrics from HTTP response headers.

    Never retains authorization, cookies, emails, request IDs, or credentials.
    Returns a list of normalized window dicts:
    ``[{label, used, limit, unit, resets_at_epoch, window_seconds, retry_after_s}]``.
    """
    if not headers or not hasattr(headers, "items"):
        return []
    now = time.time() if now_epoch is None else float(now_epoch)
    lowered = {}
    for k, v in headers.items():
        if v is None:
            continue
        key = str(k).strip().lower()
        if not key or _SENSITIVE_KEY_RE.search(key):
            continue
        if key.startswith(("anthropic-ratelimit-", "x-ratelimit-", "x-codex-")) or key in {
            "retry-after",
            "retry-after-ms",
        }:
            lowered[key] = str(v).strip()

    if not lowered:
        return []

    retry_after_epoch = None
    if "retry-after-ms" in lowered:
        ms_val = _parse_float(lowered["retry-after-ms"])
        if ms_val is not None and ms_val > 0:
            retry_after_epoch = now + min(ms_val / 1000.0, 86400.0)
    if retry_after_epoch is None and "retry-after" in lowered:
        retry_after_epoch = _parse_reset_epoch(lowered["retry-after"], now)

    windows = []

    # 1. Anthropic unified 5h / 7d utilization headers (0.0..1.0 or 0..100).
    for label in ("5h", "7d"):
        util_key = f"anthropic-ratelimit-unified-{label}-utilization"
        reset_key = f"anthropic-ratelimit-unified-{label}-reset"
        if util_key in lowered:
            util = _parse_float(lowered[util_key])
            if util is not None:
                pct = util * 100.0 if util <= 1.0 else util
                pct = max(0.0, min(100.0, pct))
                reset_epoch = _parse_reset_epoch(lowered.get(reset_key), now)
                if reset_epoch is None:
                    reset_epoch = retry_after_epoch or (now + WINDOW_SECONDS[label])
                windows.append({
                    "label": label,
                    "used": round(pct, 1),
                    "limit": 100.0,
                    "unit": "pct",
                    "resets_at_epoch": reset_epoch,
                    "window_seconds": WINDOW_SECONDS[label],
                })

    # 2. Codex primary / secondary window headers.
    for prefix, default_label in (("x-codex-primary", "5h"), ("x-codex-secondary", "7d")):
        used_key = f"{prefix}-used-percent"
        if used_key in lowered:
            pct = _parse_float(lowered[used_key])
            if pct is not None:
                pct = max(0.0, min(100.0, pct))
                win_mins = _parse_float(lowered.get(f"{prefix}-window-minutes"))
                win_sec = int(win_mins * 60) if win_mins and win_mins > 0 else WINDOW_SECONDS[default_label]
                label = "7d" if win_sec >= 86400 else "5h"
                reset_epoch = _parse_reset_epoch(lowered.get(f"{prefix}-reset-at"), now)
                if reset_epoch is None:
                    reset_epoch = retry_after_epoch or (now + win_sec)
                windows.append({
                    "label": label,
                    "used": round(pct, 1),
                    "limit": 100.0,
                    "unit": "pct",
                    "resets_at_epoch": reset_epoch,
                    "window_seconds": win_sec,
                })

    # 3. Token & Request rate-limit headers (Anthropic & OpenAI/generic x-ratelimit-*).
    header_groups = (
        (
            "tokens",
            (
                "anthropic-ratelimit-tokens-limit",
                "anthropic-ratelimit-input-tokens-limit",
                "x-ratelimit-limit-tokens",
            ),
            (
                "anthropic-ratelimit-tokens-remaining",
                "anthropic-ratelimit-input-tokens-remaining",
                "x-ratelimit-remaining-tokens",
            ),
            (
                "anthropic-ratelimit-tokens-reset",
                "anthropic-ratelimit-input-tokens-reset",
                "x-ratelimit-reset-tokens",
            ),
        ),
        (
            "requests",
            (
                "anthropic-ratelimit-requests-limit",
                "x-ratelimit-limit-requests",
                "x-ratelimit-limit",
            ),
            (
                "anthropic-ratelimit-requests-remaining",
                "x-ratelimit-remaining-requests",
                "x-ratelimit-remaining",
            ),
            (
                "anthropic-ratelimit-requests-reset",
                "x-ratelimit-reset-requests",
                "x-ratelimit-reset",
            ),
        ),
    )

    seen_labels = {w["label"] for w in windows}
    for unit, limit_keys, rem_keys, reset_keys in header_groups:
        limit_val = next((_parse_float(lowered[k]) for k in limit_keys if k in lowered), None)
        rem_val = next((_parse_float(lowered[k]) for k in rem_keys if k in lowered), None)
        reset_raw = next((lowered[k] for k in reset_keys if k in lowered), None)
        if limit_val is None and rem_val is None:
            continue
        reset_epoch = _parse_reset_epoch(reset_raw, now) or retry_after_epoch
        delta_s = max(0.0, reset_epoch - now) if reset_epoch is not None else 0.0
        if delta_s > 6 * 3600:
            label = "7d"
            win_sec = WINDOW_SECONDS["7d"]
        else:
            label = "5h"
            win_sec = max(60, int(delta_s)) if 0 < delta_s < WINDOW_SECONDS["5h"] else WINDOW_SECONDS["5h"]
        if label in seen_labels and unit == "requests":
            # Prefer token window over request window for the same label when both exist.
            continue
        used_val = None
        if limit_val is not None and rem_val is not None:
            used_val = max(0.0, limit_val - rem_val)
        elif limit_val is not None:
            used_val = 0.0
        elif rem_val is not None:
            used_val = 0.0
        windows.append({
            "label": label,
            "used": round(used_val, 4) if unit == "usd" else int(round(used_val or 0)),
            "limit": (round(limit_val, 4) if unit == "usd" else int(round(limit_val))) if limit_val is not None else None,
            "unit": unit,
            "resets_at_epoch": reset_epoch or (now + win_sec),
            "window_seconds": win_sec,
        })
        seen_labels.add(label)

    # 4. Retry-After only (e.g. 429 with no explicit limit/remaining headers)
    if not windows and retry_after_epoch is not None:
        win_sec = max(60, int(max(1.0, retry_after_epoch - now)))
        windows.append({
            "label": "5h",
            "used": 100.0,
            "limit": 100.0,
            "unit": "pct",
            "resets_at_epoch": retry_after_epoch,
            "window_seconds": win_sec,
            "rate_limited": True,
        })

    return windows


class AllowancesEngine:
    """Three-layer linked subscription allowances engine with atomic plan storage."""

    def __init__(self, state, *, home=None, which=None, environ=None, clock=None):
        self.state = Path(state)
        self.config_path = self.state / "allowances.json"
        self._home = Path(home) if home is not None else None
        self._custom_which = which
        self._which = which or (
            lambda name: _which_with_macos_path(name, env=self._resolve_env(), home=self._resolve_home())
        )
        self._environ = environ
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._header_cache = {}
        self._file_cache = {}
        self._load_persisted_headers()

    def _cache_get(self, key, mtime_ns, size):
        with self._lock:
            entry = self._file_cache.get(key)
            if entry is not None and entry[0] == mtime_ns and entry[1] == size:
                return True, entry[2]
        return False, None

    def _cache_set(self, key, mtime_ns, size, value):
        with self._lock:
            if len(self._file_cache) >= _MAX_CACHE_FILES:
                drop_keys = list(self._file_cache.keys())[: _MAX_CACHE_FILES // 2]
                for dk in drop_keys:
                    self._file_cache.pop(dk, None)
            self._file_cache[key] = (mtime_ns, size, value)

    def _now(self):
        return float(self._clock())

    def _resolve_home(self):
        if self._home is not None:
            return self._home
        env = self._resolve_env()
        if os.name == "nt" and env.get("USERPROFILE"):
            return Path(env["USERPROFILE"])
        return Path.home()

    def _resolve_env(self):
        return os.environ if self._environ is None else self._environ

    def _appdata_dirs(self, home, env):
        """Return candidate Windows/macOS/cross-platform AppData directories (never leaking host env when isolated)."""
        dirs = []
        seen = set()

        def _add(path):
            key = str(path)
            if key not in seen:
                seen.add(key)
                dirs.append(path)

        for var in ("APPDATA", "LOCALAPPDATA"):
            val = env.get(var)
            if isinstance(val, str) and val.strip():
                _add(Path(val.strip()))
        for sub in ("AppData/Roaming", "AppData/Local", "Library/Application Support"):
            cand = home / sub
            if cand.is_dir():
                _add(cand)
        return dirs

    def _read_store(self):
        if self.config_path.is_symlink() or not self.config_path.is_file():
            return {"version": 1, "local_scan_enabled": True, "plans": {}, "headers": {}}
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "local_scan_enabled": True, "plans": {}, "headers": {}}
        if not isinstance(raw, dict):
            return {"version": 1, "local_scan_enabled": True, "plans": {}, "headers": {}}
        plans = raw.get("plans") if isinstance(raw.get("plans"), dict) else {}
        headers = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
        local_scan = raw.get("local_scan_enabled", True)
        if not isinstance(local_scan, bool):
            local_scan = True
        return {
            "version": 1,
            "local_scan_enabled": local_scan,
            "plans": dict(plans),
            "headers": dict(headers),
        }

    def _load_persisted_headers(self):
        data = self._read_store()
        with self._lock:
            self._header_cache = dict(data.get("headers", {}))

    def _save_store(self, data):
        local_scan = data.get("local_scan_enabled", True)
        if not isinstance(local_scan, bool):
            local_scan = True
        _atomic_write_json(self.config_path, {
            "version": 1,
            "local_scan_enabled": local_scan,
            "plans": data.get("plans", {}),
            "headers": data.get("headers", {}),
        })

    def is_local_scan_enabled(self):
        """Return whether read-only local CLI presence & numeric usage scanning is enabled."""
        with self._lock:
            return bool(self._read_store().get("local_scan_enabled", True))

    def get_settings(self):
        """Return persisted allowances privacy & local scan settings."""
        return {"local_scan_enabled": self.is_local_scan_enabled()}

    def update_settings(self, data):
        """Atomically update persisted allowances settings in .relay/allowances.json."""
        if not isinstance(data, dict):
            raise Fault(400, "额度设置须为 JSON 对象")
        allowed = {"local_scan_enabled"}
        if data.keys() - allowed or "local_scan_enabled" not in data:
            raise Fault(400, "额度设置仅支持布尔字段 local_scan_enabled")
        value = data["local_scan_enabled"]
        if not isinstance(value, bool):
            raise Fault(400, "local_scan_enabled 须为布尔值")
        with self._lock:
            store_data = self._read_store()
            store_data["local_scan_enabled"] = value
            self._save_store(store_data)
        snap = self.snapshot()
        return {"ok": True, "local_scan_enabled": value, **snap}

    # ------------------------------------------------------------------
    # Layer 1: Passive Gateway Header Ingestion
    # ------------------------------------------------------------------

    def record_headers(self, provider, headers, alias=None, *, now=None):
        """Parse and record rate-limit headers from an upstream gateway response."""
        now_epoch = self._now() if now is None else float(now)
        windows = parse_rate_limit_headers(headers, now_epoch=now_epoch)
        if not windows:
            return None
        sub_id = _canonical_sub_id(provider, alias)
        entry = {
            "id": sub_id,
            "provider": str(provider or sub_id).strip().lower()[:48] or sub_id,
            "recorded_at": now_epoch,
            "windows": windows,
        }
        with self._lock:
            self._header_cache[sub_id] = entry
            store_data = self._read_store()
            store_data["headers"][sub_id] = entry
            try:
                self._save_store(store_data)
            except (OSError, Fault):
                pass
        return entry

    # ------------------------------------------------------------------
    # Layer 2: Read-only Local CLI Probes + SQLite Usage Ledger
    # ------------------------------------------------------------------

    def _probe_local_presence(self):
        home = self._resolve_home()
        env = self._resolve_env()
        win_appdata_dirs = {
            "codex": ("codex",),
            "claude": ("Claude", "claude"),
            "antigravity": ("gemini", "Antigravity"),
            "gemini_cli": ("gemini",),
            "hermes": ("hermes",),
            "opencode": ("opencode",),
            "openclaw": ("openclaw",),
            "copilot": ("GitHub Copilot", "github-copilot"),
            "cursor": ("Cursor", "cursor"),
            "windsurf": ("Windsurf", "windsurf"),
            "qwen": ("qwen",),
            "moonshot_kimi": ("kimi",),
        }
        appdata_bases = self._appdata_dirs(home, env)
        detected = {}
        for spec in BUILTIN_SUBSCRIPTIONS:
            sid = spec["id"]
            bin_found = any(bool(self._which(b)) for b in spec["binaries"])
            dir_found = False
            for rel in spec["config_dirs"]:
                try:
                    candidate = home / rel
                    if candidate.exists() and (sid == "openclaw" or not candidate.is_symlink()):
                        dir_found = True
                        break
                except OSError:
                    continue
            if not dir_found and sid == "openclaw":
                oc_env = env.get("OPENCLAW_HOME")
                if isinstance(oc_env, str) and oc_env.strip():
                    try:
                        oc_root = Path(oc_env.strip())
                        if (oc_root / "agents").is_dir() or (oc_root / ".openclaw").is_dir() or (oc_root / "openclaw.json").is_file():
                            dir_found = True
                    except OSError:
                        pass
            if not dir_found and (os.name == "nt" or appdata_bases):
                for base in appdata_bases:
                    for sub in win_appdata_dirs.get(sid, ()):
                        try:
                            candidate = base / sub
                            if candidate.exists() and not candidate.is_symlink():
                                dir_found = True
                                break
                        except OSError:
                            continue
                    if dir_found:
                        break
            env_found = any(
                bool(env.get(var))
                for var in spec["env_hints"]
                if var != "OPENCLAW_HOME"
            )
            detected[sid] = bool(bin_found or dir_found or env_found)
        return detected

    def _find_usage_dbs(self):
        candidates = []
        primary = self.state / "gateway-usage.sqlite"
        if primary.is_file() and not primary.is_symlink():
            candidates.append(primary)
        gw_cfg = self.state / "model-profiles" / "gateway.json"
        if gw_cfg.is_file() and not gw_cfg.is_symlink():
            try:
                cfg = json.loads(gw_cfg.read_text(encoding="utf-8"))
                usage_db = cfg.get("usage_db") if isinstance(cfg, dict) else None
                if isinstance(usage_db, str) and usage_db.strip():
                    p = Path(usage_db)
                    if not p.is_absolute():
                        p = self.state.parent / p
                    if p.is_file() and not p.is_symlink() and p.resolve() not in {c.resolve() for c in candidates}:
                        candidates.append(p)
            except (OSError, ValueError):
                pass
        return candidates

    def _read_ledger_consumption(self, now_epoch):
        """Aggregate 5h, 7d, and 30d consumption per subscription from gateway SQLite ledger."""
        buckets = {}
        cutoff_30d = now_epoch - WINDOW_SECONDS["monthly"]
        cutoff_7d = now_epoch - WINDOW_SECONDS["7d"]
        cutoff_5h = now_epoch - WINDOW_SECONDS["5h"]

        for db_path in self._find_usage_dbs():
            conn = _sqlite_ro_connect(db_path, timeout=2.0)
            if conn is None:
                continue
            try:
                with closing(conn):
                    if not _table_columns(conn, "requests"):
                        continue
                    rows = conn.execute(
                        """
                        SELECT timestamp, alias, model, upstream_name, agent,
                               prompt_tokens, completion_tokens, estimated_cost_usd
                        FROM requests
                        ORDER BY id DESC
                        LIMIT 10000
                        """
                    ).fetchall()
            except sqlite3.Error:
                continue

            for row in rows:
                ts = _parse_iso_epoch(row["timestamp"])
                if ts is None or ts < cutoff_30d or ts > now_epoch + 300:
                    continue
                sub_id = self._match_ledger_row(row)
                if not sub_id:
                    continue
                tokens = max(0, int(row["prompt_tokens"] or 0)) + max(0, int(row["completion_tokens"] or 0))
                usd = max(0.0, float(row["estimated_cost_usd"] or 0.0))
                entry = buckets.setdefault(sub_id, {
                    "5h": {"tokens": 0, "usd": 0.0, "requests": 0, "oldest": None},
                    "7d": {"tokens": 0, "usd": 0.0, "requests": 0, "oldest": None},
                    "monthly": {"tokens": 0, "usd": 0.0, "requests": 0, "oldest": None},
                })
                for label, cutoff in (("5h", cutoff_5h), ("7d", cutoff_7d), ("monthly", cutoff_30d)):
                    if ts >= cutoff:
                        win = entry[label]
                        win["tokens"] += tokens
                        win["usd"] = round(win["usd"] + usd, 6)
                        win["requests"] += 1
                        if win["oldest"] is None or ts < win["oldest"]:
                            win["oldest"] = ts
        return buckets

    # ------------------------------------------------------------------
    # Layer 2b: Fast, Bounded, mtime-Cached Read-Only Local CLI Telemetry
    # ------------------------------------------------------------------

    @staticmethod
    def _empty_local_telemetry():
        return {
            "used_5h_tokens": 0,
            "used_7d_tokens": 0,
            "requests_5h": 0,
            "requests_7d": 0,
            "estimated_cost_5h_usd": 0.0,
            "estimated_cost_7d_usd": 0.0,
            "oldest_5h": None,
            "oldest_7d": None,
            "rate_limits": [],
            "rate_limit_expired": False,
            "plan_type": None,
            "credits": None,
            "conversations_total": 0,
            "conversations_7d": 0,
            "conversations_running": 0,
            "has_telemetry_data": False,
        }

    def _parse_codex_rl_file(self, path, mtime_ns, size):
        cache_key = ("codex_rl", str(path))
        hit, cached = self._cache_get(cache_key, mtime_ns, size)
        if hit:
            return cached

        result = None
        try:
            with path.open("rb") as fh:
                if size > _CODEX_TAIL_BYTES:
                    fh.seek(size - _CODEX_TAIL_BYTES)
                    fh.readline()
                chunk = fh.read(_CODEX_TAIL_BYTES + 1024).decode("utf-8", errors="ignore")
            lines = chunk.splitlines()
            if not any('"token_count"' in ln for ln in lines) and size <= 4 * 1024 * 1024 and size > _CODEX_TAIL_BYTES:
                with path.open("rb") as fh:
                    chunk = fh.read(4 * 1024 * 1024).decode("utf-8", errors="ignore")
                lines = chunk.splitlines()

            for line in reversed(lines):
                if '"token_count"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                payload = obj.get("payload")
                if not isinstance(payload, dict) or payload.get("type") != "token_count":
                    continue
                rl = payload.get("rate_limits")
                if not isinstance(rl, dict):
                    continue
                if not isinstance(rl.get("primary"), dict) and not isinstance(rl.get("secondary"), dict):
                    continue
                # An append or a manual rescan must not make an old reading look new.
                reported_at = _norm_epoch(obj.get("timestamp"))
                ev_ts = reported_at or (mtime_ns / 1e9)
                # Strip to strictly safe numeric/enum fields only.
                safe_rl = {}
                for slot in ("primary", "secondary"):
                    raw_slot = rl.get(slot)
                    if isinstance(raw_slot, dict):
                        used_pct = _parse_float(raw_slot.get("used_percent"))
                        if used_pct is not None:
                            safe_rl[slot] = {
                                "used_percent": max(0.0, min(100.0, used_pct)),
                                "window_minutes": _parse_float(raw_slot.get("window_minutes")),
                                "resets_at": _norm_epoch(raw_slot.get("resets_at")),
                            }
                if not safe_rl:
                    continue
                plan_type = rl.get("plan_type")
                if isinstance(plan_type, str) and plan_type.strip() and not PRIVATE_MATERIAL.search(plan_type):
                    safe_rl["plan_type"] = plan_type.strip()[:32]
                raw_credits = rl.get("credits")
                if isinstance(raw_credits, dict):
                    safe_rl["credits"] = {
                        "has_credits": bool(raw_credits.get("has_credits")),
                        "unlimited": bool(raw_credits.get("unlimited")),
                        "balance": _parse_float(raw_credits.get("balance")),
                    }
                if reported_at and 0 < reported_at < 253402300800:
                    safe_rl["reported_at"] = int(reported_at)
                result = (ev_ts, safe_rl)
                break
        except OSError:
            result = None

        self._cache_set(cache_key, mtime_ns, size, result)
        return result

    def _parse_codex_tokens_file(self, path, mtime_ns, size):
        cache_key = ("codex_tok", str(path))
        hit, cached = self._cache_get(cache_key, mtime_ns, size)
        if hit:
            return cached

        records = []
        if size <= _MAX_SINGLE_JSONL_BYTES:
            try:
                max_total = 0
                last_ts = mtime_ns / 1e9
                with path.open("r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if '"token_count"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        payload = obj.get("payload")
                        if not isinstance(payload, dict) or payload.get("type") != "token_count":
                            continue
                        info = payload.get("info")
                        if not isinstance(info, dict):
                            continue
                        ts = _norm_epoch(obj.get("timestamp")) or (mtime_ns / 1e9)
                        last_ts = ts
                        ltu = info.get("last_token_usage")
                        if isinstance(ltu, dict):
                            tok = _safe_int(ltu.get("total_tokens"))
                            if tok <= 0:
                                tok = (
                                    _safe_int(ltu.get("input_tokens"))
                                    + _safe_int(ltu.get("output_tokens"))
                                    + _safe_int(ltu.get("cached_input_tokens"))
                                    + _safe_int(ltu.get("reasoning_output_tokens"))
                                )
                            if tok > 0:
                                records.append((ts, tok))
                        ttu = info.get("total_token_usage")
                        if isinstance(ttu, dict):
                            tt = _safe_int(ttu.get("total_tokens"))
                            if tt > max_total:
                                max_total = tt
                if not records and max_total > 0:
                    records.append((last_ts, max_total))
            except OSError:
                records = []

        self._cache_set(cache_key, mtime_ns, size, records)
        return records

    def _collect_codex(self, home, env, now_epoch):
        out = self._empty_local_telemetry()
        cutoff_5h = now_epoch - WINDOW_SECONDS["5h"]
        cutoff_7d = now_epoch - WINDOW_SECONDS["7d"]

        codex_dirs = []
        primary_dir = home / ".codex"
        if primary_dir.is_dir():
            codex_dirs.append(primary_dir)
        for base in self._appdata_dirs(home, env):
            cand = base / "codex"
            if cand.is_dir():
                codex_dirs.append(cand)
        if not codex_dirs:
            return out

        # Part A: Rate limits from newest Codex sessions JSONL files.
        best_rl = None
        best_key = (-1.0, -1.0)
        recent_files = []
        for cdir in codex_dirs:
            sess_dir = cdir / "sessions"
            if not sess_dir.is_dir():
                continue
            files = _walk_jsonl_files(sess_dir, max_depth=5, cutoff_mtime=None, max_files=_MAX_CODEX_RL_FILES)
            recent_files.extend(files)
            for mtime_ns, size, fpath in files:
                parsed = self._parse_codex_rl_file(fpath, mtime_ns, size)
                if not parsed:
                    continue
                ev_ts, rl = parsed
                max_res = max(
                    (
                        float(rl[s]["resets_at"])
                        for s in ("primary", "secondary")
                        if s in rl and rl[s].get("resets_at") is not None
                    ),
                    default=0.0,
                )
                sort_key = (ev_ts, max_res)
                if sort_key > best_key:
                    best_key = sort_key
                    best_rl = rl

        if best_rl:
            seen_labels = set()
            rl_windows = []
            for slot, default_label in (("primary", "5h"), ("secondary", "7d")):
                info = best_rl.get(slot)
                if not isinstance(info, dict):
                    continue
                win_mins = info.get("window_minutes")
                win_sec = int(win_mins * 60) if win_mins and win_mins > 0 else WINDOW_SECONDS[default_label]
                label = "7d" if win_sec >= 86400 else "5h"
                if label in seen_labels:
                    continue
                seen_labels.add(label)
                res_ep = info.get("resets_at")
                res_int = int(round(res_ep)) if res_ep is not None else None
                expired = bool(res_ep is not None and res_ep <= now_epoch)
                rl_windows.append({
                    "label": label,
                    "used_pct": round(float(info["used_percent"]), 1),
                    "window_seconds": win_sec,
                    "resets_at": res_int,
                    "expired": expired,
                })
            out["rate_limits"] = rl_windows
            out["rate_limit_reported_at"] = best_rl.get("reported_at")
            out["rate_limit_expired"] = bool(rl_windows and all(w["expired"] for w in rl_windows))
            out["plan_type"] = best_rl.get("plan_type")
            out["credits"] = best_rl.get("credits")
            if any(not w["expired"] for w in rl_windows):
                out["has_telemetry_data"] = True

        # Part B: Real 5h/7d token totals from ~/.codex/state_5.sqlite (read-only).
        sqlite_found_tokens = False
        for cdir in codex_dirs:
            db_path = cdir / "state_5.sqlite"
            conn = _sqlite_ro_connect(db_path)
            if conn is None:
                continue
            try:
                with closing(conn):
                    cols = _table_columns(conn, "threads")
                    if not {"updated_at", "tokens_used"}.issubset(cols):
                        continue
                    rows = conn.execute(
                        """
                        SELECT updated_at, tokens_used
                        FROM threads
                        WHERE (updated_at >= ? AND updated_at < 1000000000000)
                           OR updated_at >= ?
                        """,
                        (cutoff_7d, cutoff_7d * 1000.0),
                    ).fetchall()
                for row in rows:
                    ts = _norm_epoch(row["updated_at"])
                    if ts is None or ts < cutoff_7d or ts > now_epoch + 300:
                        continue
                    tok = _safe_int(row["tokens_used"])
                    out["used_7d_tokens"] += tok
                    if tok > 0:
                        sqlite_found_tokens = True
                    out["requests_7d"] += 1
                    if out["oldest_7d"] is None or ts < out["oldest_7d"]:
                        out["oldest_7d"] = ts
                    if ts >= cutoff_5h:
                        out["used_5h_tokens"] += tok
                        out["requests_5h"] += 1
                        if out["oldest_5h"] is None or ts < out["oldest_5h"]:
                            out["oldest_5h"] = ts
                break
            except sqlite3.Error:
                continue

        # Fallback: sum recent JSONL token_count records if state_5.sqlite absent or had 0 tokens.
        if not sqlite_found_tokens and recent_files:
            file_mtime_cut = min(cutoff_7d, time.time() - WINDOW_SECONDS["7d"]) - 3600
            for mtime_ns, size, fpath in recent_files:
                if (mtime_ns / 1e9) < file_mtime_cut:
                    continue
                for ts, tok in self._parse_codex_tokens_file(fpath, mtime_ns, size):
                    if ts < cutoff_7d or ts > now_epoch + 300:
                        continue
                    out["used_7d_tokens"] += tok
                    out["requests_7d"] += 1
                    if out["oldest_7d"] is None or ts < out["oldest_7d"]:
                        out["oldest_7d"] = ts
                    if ts >= cutoff_5h:
                        out["used_5h_tokens"] += tok
                        out["requests_5h"] += 1
                        if out["oldest_5h"] is None or ts < out["oldest_5h"]:
                            out["oldest_5h"] = ts

        if out["used_5h_tokens"] > 0 or out["used_7d_tokens"] > 0:
            out["has_telemetry_data"] = True
        return out

    def _parse_claude_jsonl(self, path, mtime_ns, size):
        cache_key = ("claude", str(path))
        hit, cached = self._cache_get(cache_key, mtime_ns, size)
        if hit:
            return cached

        by_msg_id = {}
        anon_records = []
        if size <= _MAX_SINGLE_JSONL_BYTES:
            try:
                with path.open("r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if '"usage"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
                        usage = msg.get("usage")
                        if not isinstance(usage, dict):
                            continue
                        in_t = _safe_int(usage.get("input_tokens"))
                        out_t = _safe_int(usage.get("output_tokens"))
                        cr_t = _safe_int(usage.get("cache_read_input_tokens"))
                        cc_t = _safe_int(usage.get("cache_creation_input_tokens"))
                        total = in_t + out_t + cr_t + cc_t
                        if total <= 0:
                            continue
                        ts = _norm_epoch(obj.get("timestamp")) or (mtime_ns / 1e9)
                        model = msg.get("model") or obj.get("requestedModel") or ""
                        cost = _estimate_claude_cost_usd(model, in_t, out_t, cr_t, cc_t)
                        msg_id = msg.get("id")
                        if isinstance(msg_id, str) and msg_id:
                            prev = by_msg_id.get(msg_id)
                            if prev is None or out_t >= prev[3]:
                                by_msg_id[msg_id] = (ts, total, cost, out_t)
                        else:
                            anon_records.append((ts, total, cost))
            except OSError:
                by_msg_id.clear()
                anon_records.clear()

        records = [(r[0], r[1], r[2]) for r in by_msg_id.values()] + anon_records
        self._cache_set(cache_key, mtime_ns, size, records)
        return records

    def _collect_claude(self, home, env, now_epoch):
        out = self._empty_local_telemetry()
        cutoff_5h = now_epoch - WINDOW_SECONDS["5h"]
        cutoff_7d = now_epoch - WINDOW_SECONDS["7d"]

        roots = []
        for cand in (
            home / ".claude" / "projects",
            *[base / sub / "projects" for base in self._appdata_dirs(home, env) for sub in ("Claude", "claude")],
        ):
            if cand.is_dir():
                resolved = cand.resolve()
                if resolved not in roots:
                    roots.append(resolved)
        if not roots:
            return out

        file_mtime_cut = min(cutoff_7d, time.time() - WINDOW_SECONDS["7d"]) - 3600
        for root in roots:
            files = _walk_jsonl_files(root, max_depth=4, cutoff_mtime=file_mtime_cut, max_files=300)
            for mtime_ns, size, fpath in files:
                for ts, tok, cost in self._parse_claude_jsonl(fpath, mtime_ns, size):
                    if ts < cutoff_7d or ts > now_epoch + 300:
                        continue
                    out["used_7d_tokens"] += tok
                    out["requests_7d"] += 1
                    out["estimated_cost_7d_usd"] += cost
                    if out["oldest_7d"] is None or ts < out["oldest_7d"]:
                        out["oldest_7d"] = ts
                    if ts >= cutoff_5h:
                        out["used_5h_tokens"] += tok
                        out["requests_5h"] += 1
                        out["estimated_cost_5h_usd"] += cost
                        if out["oldest_5h"] is None or ts < out["oldest_5h"]:
                            out["oldest_5h"] = ts

        if out["used_7d_tokens"] > 0 or out["requests_7d"] > 0:
            out["has_telemetry_data"] = True
        return out

    def _collect_hermes(self, home, env, now_epoch):
        out = self._empty_local_telemetry()
        cutoff_5h = now_epoch - WINDOW_SECONDS["5h"]
        cutoff_7d = now_epoch - WINDOW_SECONDS["7d"]

        candidates = [
            home / ".hermes" / "state.db",
            home / ".config" / "hermes" / "state.db",
            *[base / "hermes" / "state.db" for base in self._appdata_dirs(home, env)],
        ]
        for db_path in candidates:
            conn = _sqlite_ro_connect(db_path)
            if conn is None:
                continue
            try:
                with closing(conn):
                    cols = _table_columns(conn, "session_model_usage")
                    if "last_seen" not in cols:
                        continue
                    in_expr = "COALESCE(input_tokens, 0)" if "input_tokens" in cols else "0"
                    out_expr = "COALESCE(output_tokens, 0)" if "output_tokens" in cols else "0"
                    cr_expr = "COALESCE(cache_read_tokens, 0)" if "cache_read_tokens" in cols else "0"
                    rs_expr = "COALESCE(reasoning_tokens, 0)" if "reasoning_tokens" in cols else "0"
                    calls_expr = "COALESCE(api_call_count, 0)" if "api_call_count" in cols else "0"
                    act_expr = "COALESCE(actual_cost_usd, 0.0)" if "actual_cost_usd" in cols else "0.0"
                    est_expr = "COALESCE(estimated_cost_usd, 0.0)" if "estimated_cost_usd" in cols else "0.0"
                    rows = conn.execute(
                        f"""
                        SELECT last_seen,
                               {in_expr} AS in_t,
                               {out_expr} AS out_t,
                               {cr_expr} AS cr_t,
                               {rs_expr} AS rs_t,
                               {calls_expr} AS calls,
                               {act_expr} AS actual_usd,
                               {est_expr} AS est_usd
                        FROM session_model_usage
                        WHERE (last_seen >= ? AND last_seen < 1000000000000)
                           OR last_seen >= ?
                        """,
                        (cutoff_7d, cutoff_7d * 1000.0),
                    ).fetchall()
                for row in rows:
                    ts = _norm_epoch(row["last_seen"])
                    if ts is None or ts < cutoff_7d or ts > now_epoch + 300:
                        continue
                    tok = _safe_int(row["in_t"]) + _safe_int(row["out_t"]) + _safe_int(row["cr_t"]) + _safe_int(row["rs_t"])
                    calls = _safe_int(row["calls"]) or (1 if tok > 0 else 0)
                    actual_usd = _safe_nonneg_float(row["actual_usd"])
                    est_usd = _safe_nonneg_float(row["est_usd"])
                    usd = actual_usd if actual_usd > 0.0 else est_usd
                    out["used_7d_tokens"] += tok
                    out["requests_7d"] += calls
                    out["estimated_cost_7d_usd"] += usd
                    if out["oldest_7d"] is None or ts < out["oldest_7d"]:
                        out["oldest_7d"] = ts
                    if ts >= cutoff_5h:
                        out["used_5h_tokens"] += tok
                        out["requests_5h"] += calls
                        out["estimated_cost_5h_usd"] += usd
                        if out["oldest_5h"] is None or ts < out["oldest_5h"]:
                            out["oldest_5h"] = ts
                break
            except sqlite3.Error:
                continue

        if out["used_7d_tokens"] > 0 or out["requests_7d"] > 0:
            out["has_telemetry_data"] = True
        return out

    def _collect_opencode(self, home, env, now_epoch):
        out = self._empty_local_telemetry()
        cutoff_5h = now_epoch - WINDOW_SECONDS["5h"]
        cutoff_7d = now_epoch - WINDOW_SECONDS["7d"]

        candidates = [
            home / ".local" / "share" / "opencode" / "opencode.db",
            home / ".config" / "opencode" / "opencode.db",
            *[base / "opencode" / "opencode.db" for base in self._appdata_dirs(home, env)],
        ]
        for db_path in candidates:
            conn = _sqlite_ro_connect(db_path)
            if conn is None:
                continue
            try:
                sess_5h_tok = sess_7d_tok = 0
                sess_5h_cnt = sess_7d_cnt = 0
                sess_5h_cost = sess_7d_cost = 0.0
                msg_5h_tok = msg_7d_tok = 0
                msg_5h_cnt = msg_7d_cnt = 0
                msg_5h_cost = msg_7d_cost = 0.0
                oldest_5h = oldest_7d = None

                with closing(conn):
                    s_cols = _table_columns(conn, "session")
                    if s_cols and ("time_updated" in s_cols or "time_created" in s_cols):
                        ts_col = "COALESCE(time_updated, time_created)" if {"time_updated", "time_created"}.issubset(s_cols) else (
                            "time_updated" if "time_updated" in s_cols else "time_created"
                        )
                        ti = "COALESCE(tokens_input, 0)" if "tokens_input" in s_cols else "0"
                        to = "COALESCE(tokens_output, 0)" if "tokens_output" in s_cols else "0"
                        tr = "COALESCE(tokens_reasoning, 0)" if "tokens_reasoning" in s_cols else "0"
                        tcr = "COALESCE(tokens_cache_read, 0)" if "tokens_cache_read" in s_cols else "0"
                        tcw = "COALESCE(tokens_cache_write, 0)" if "tokens_cache_write" in s_cols else "0"
                        cost_expr = "COALESCE(cost, 0.0)" if "cost" in s_cols else "0.0"
                        rows = conn.execute(
                            f"""
                            SELECT {ts_col} AS ts, {ti} AS ti, {to} AS to_t, {tr} AS tr,
                                   {tcr} AS tcr, {tcw} AS tcw, {cost_expr} AS cost
                            FROM session
                            WHERE ({ts_col} >= ? AND {ts_col} < 1000000000000)
                               OR {ts_col} >= ?
                            """,
                            (cutoff_7d, cutoff_7d * 1000.0),
                        ).fetchall()
                        for row in rows:
                            ts = _norm_epoch(row["ts"])
                            if ts is None or ts < cutoff_7d or ts > now_epoch + 300:
                                continue
                            tok = (
                                _safe_int(row["ti"]) + _safe_int(row["to_t"]) + _safe_int(row["tr"])
                                + _safe_int(row["tcr"]) + _safe_int(row["tcw"])
                            )
                            usd = _safe_nonneg_float(row["cost"])
                            sess_7d_tok += tok
                            sess_7d_cnt += 1
                            sess_7d_cost += usd
                            if oldest_7d is None or ts < oldest_7d:
                                oldest_7d = ts
                            if ts >= cutoff_5h:
                                sess_5h_tok += tok
                                sess_5h_cnt += 1
                                sess_5h_cost += usd
                                if oldest_5h is None or ts < oldest_5h:
                                    oldest_5h = ts

                    m_cols = _table_columns(conn, "message")
                    if m_cols and ("time_created" in m_cols or "time_updated" in m_cols):
                        mts_col = "COALESCE(time_created, time_updated)" if {"time_created", "time_updated"}.issubset(m_cols) else (
                            "time_created" if "time_created" in m_cols else "time_updated"
                        )
                        has_data = "data" in m_cols
                        data_sel = ", data" if has_data else ""
                        rows = conn.execute(
                            f"""
                            SELECT {mts_col} AS ts{data_sel}
                            FROM message
                            WHERE ({mts_col} >= ? AND {mts_col} < 1000000000000)
                               OR {mts_col} >= ?
                            LIMIT 10000
                            """,
                            (cutoff_7d, cutoff_7d * 1000.0),
                        ).fetchall()
                        for row in rows:
                            ts = _norm_epoch(row["ts"])
                            if ts is None or ts < cutoff_7d or ts > now_epoch + 300:
                                continue
                            tok = 0
                            usd = 0.0
                            if has_data and isinstance(row["data"], str) and row["data"].startswith("{"):
                                try:
                                    obj = json.loads(row["data"])
                                except ValueError:
                                    obj = None
                                if isinstance(obj, dict):
                                    t_info = obj.get("tokens")
                                    if isinstance(t_info, dict):
                                        cache = t_info.get("cache") if isinstance(t_info.get("cache"), dict) else {}
                                        tok = (
                                            _safe_int(t_info.get("input"))
                                            + _safe_int(t_info.get("output"))
                                            + _safe_int(t_info.get("reasoning"))
                                            + _safe_int(cache.get("read"))
                                            + _safe_int(cache.get("write"))
                                        )
                                    usd = _safe_nonneg_float(obj.get("cost"))
                            msg_7d_tok += tok
                            msg_7d_cnt += 1
                            msg_7d_cost += usd
                            if oldest_7d is None or ts < oldest_7d:
                                oldest_7d = ts
                            if ts >= cutoff_5h:
                                msg_5h_tok += tok
                                msg_5h_cnt += 1
                                msg_5h_cost += usd
                                if oldest_5h is None or ts < oldest_5h:
                                    oldest_5h = ts

                out["used_5h_tokens"] = max(sess_5h_tok, msg_5h_tok)
                out["used_7d_tokens"] = max(sess_7d_tok, msg_7d_tok)
                out["requests_5h"] = msg_5h_cnt if msg_5h_cnt > 0 else sess_5h_cnt
                out["requests_7d"] = msg_7d_cnt if msg_7d_cnt > 0 else sess_7d_cnt
                out["estimated_cost_5h_usd"] = max(sess_5h_cost, msg_5h_cost)
                out["estimated_cost_7d_usd"] = max(sess_7d_cost, msg_7d_cost)
                out["oldest_5h"] = oldest_5h
                out["oldest_7d"] = oldest_7d
                break
            except sqlite3.Error:
                continue

        if out["used_7d_tokens"] > 0 or out["requests_7d"] > 0:
            out["has_telemetry_data"] = True
        return out

    def _parse_antigravity_transcript(self, path, mtime_ns, size):
        cache_key = ("antigravity", str(path))
        hit, cached = self._cache_get(cache_key, mtime_ns, size)
        if hit:
            return cached

        records = []
        if size <= _MAX_SINGLE_JSONL_BYTES:
            try:
                with path.open("r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if '"input_tokens"' not in line and '"output_tokens"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        tok = (
                            _safe_int(obj.get("input_tokens"))
                            + _safe_int(obj.get("output_tokens"))
                            + _safe_int(obj.get("cache_read_tokens"))
                        )
                        if tok <= 0:
                            continue
                        ts = _norm_epoch(obj.get("created_at") or obj.get("timestamp")) or (mtime_ns / 1e9)
                        records.append((ts, tok))
            except OSError:
                records = []

        self._cache_set(cache_key, mtime_ns, size, records)
        return records

    def _collect_antigravity(self, home, env, now_epoch):
        out = self._empty_local_telemetry()
        cutoff_5h = now_epoch - WINDOW_SECONDS["5h"]
        cutoff_7d = now_epoch - WINDOW_SECONDS["7d"]

        roots = []
        for cand in (
            home / ".gemini" / "antigravity",
            *[base / "Antigravity" for base in self._appdata_dirs(home, env)],
        ):
            if cand.is_dir():
                resolved = cand.resolve()
                if resolved not in roots:
                    roots.append(resolved)
        if not roots:
            return out

        file_mtime_cut = min(cutoff_7d, time.time() - WINDOW_SECONDS["7d"]) - 3600
        for agy_root in roots:
            # Part A: brain/*/.system_generated/logs/transcript.jsonl
            brain_dir = agy_root / "brain"
            if brain_dir.is_dir():
                transcript_files = []
                try:
                    with os.scandir(brain_dir) as it:
                        for entry in it:
                            try:
                                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                                    continue
                                tf = Path(entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
                                if tf.is_file() and not tf.is_symlink():
                                    st = tf.stat()
                                    if st.st_mtime >= file_mtime_cut:
                                        transcript_files.append((st.st_mtime_ns, st.st_size, tf))
                            except OSError:
                                continue
                except OSError:
                    transcript_files = []
                transcript_files.sort(key=lambda item: item[0], reverse=True)
                for mtime_ns, size, tf in transcript_files[:_MAX_JSONL_SCAN_FILES]:
                    for ts, tok in self._parse_antigravity_transcript(tf, mtime_ns, size):
                        if ts < cutoff_7d or ts > now_epoch + 300:
                            continue
                        out["used_7d_tokens"] += tok
                        out["requests_7d"] += 1
                        if out["oldest_7d"] is None or ts < out["oldest_7d"]:
                            out["oldest_7d"] = ts
                        if ts >= cutoff_5h:
                            out["used_5h_tokens"] += tok
                            out["requests_5h"] += 1
                            if out["oldest_5h"] is None or ts < out["oldest_5h"]:
                                out["oldest_5h"] = ts

            # Part B: conversation_summaries.db (counts & timestamps ONLY, zero text/credentials).
            cdb = agy_root / "conversation_summaries.db"
            conn = _sqlite_ro_connect(cdb)
            if conn is not None:
                try:
                    with closing(conn):
                        cols = _table_columns(conn, "conversation_summaries")
                        if cols:
                            status_expr = "status" if "status" in cols else "''"
                            mod_expr = "last_modified_time" if "last_modified_time" in cols else "NULL"
                            rows = conn.execute(
                                f"SELECT {status_expr} AS status, {mod_expr} AS mod_time FROM conversation_summaries"
                            ).fetchall()
                        else:
                            rows = []
                    for row in rows:
                        out["conversations_total"] += 1
                        st_text = str(row["status"] or "").upper()
                        if "RUNNING" in st_text:
                            out["conversations_running"] += 1
                        mt = _norm_epoch(row["mod_time"])
                        if mt is not None and mt >= cutoff_7d:
                            out["conversations_7d"] += 1
                except sqlite3.Error:
                    pass

        if out["used_7d_tokens"] > 0 or out["requests_7d"] > 0 or out["conversations_total"] > 0:
            out["has_telemetry_data"] = True
        return out

    def _parse_openclaw_jsonl(self, path, mtime_ns, size):
        cache_key = ("openclaw", str(path))
        hit, cached = self._cache_get(cache_key, mtime_ns, size)
        if hit:
            return cached

        records = []
        if size <= _MAX_SINGLE_JSONL_BYTES:
            try:
                with path.open("r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if '"usage"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        msg = obj.get("message")
                        usage = msg.get("usage") if isinstance(msg, dict) else obj.get("usage")
                        if not isinstance(usage, dict):
                            continue
                        total = _safe_int(usage.get("totalTokens")) or _safe_int(usage.get("total_tokens"))
                        if total <= 0:
                            total = (
                                _safe_int(usage.get("input"))
                                + _safe_int(usage.get("output"))
                                + _safe_int(usage.get("cacheRead"))
                                + _safe_int(usage.get("cacheWrite"))
                                + _safe_int(usage.get("input_tokens"))
                                + _safe_int(usage.get("output_tokens"))
                                + _safe_int(usage.get("cache_read_tokens"))
                                + _safe_int(usage.get("cache_write_tokens"))
                            )
                        raw_cost = usage.get("cost")
                        if isinstance(raw_cost, dict):
                            cost = _safe_nonneg_float(raw_cost.get("total") or raw_cost.get("usd"))
                        else:
                            cost = _safe_nonneg_float(raw_cost if raw_cost is not None else usage.get("cost_usd"))
                        if total <= 0 and cost <= 0.0:
                            continue
                        ts = _norm_epoch(obj.get("timestamp") or obj.get("created_at")) or (mtime_ns / 1e9)
                        records.append((ts, total, cost))
            except OSError:
                records = []

        self._cache_set(cache_key, mtime_ns, size, records)
        return records

    def _collect_openclaw(self, home, env, now_epoch):
        out = self._empty_local_telemetry()
        cutoff_5h = now_epoch - WINDOW_SECONDS["5h"]
        cutoff_7d = now_epoch - WINDOW_SECONDS["7d"]

        agents_roots = []
        raw_oc = env.get("OPENCLAW_HOME")
        candidates = []
        if isinstance(raw_oc, str) and raw_oc.strip():
            oc_base = Path(raw_oc.strip())
            candidates.extend([oc_base / "agents", oc_base / ".openclaw" / "agents"])
        candidates.extend([
            home / ".openclaw" / "agents",
            home / ".config" / "openclaw" / "agents",
            *[base / "openclaw" / "agents" for base in self._appdata_dirs(home, env)],
        ])
        for cand in candidates:
            try:
                if cand.is_dir():
                    resolved = cand.resolve()
                    if resolved not in agents_roots:
                        agents_roots.append(resolved)
            except OSError:
                continue
        if not agents_roots:
            return out

        file_mtime_cut = min(cutoff_7d, time.time() - WINDOW_SECONDS["7d"]) - 3600
        session_files = []
        for aroot in agents_roots:
            try:
                with os.scandir(aroot) as it:
                    for agent_ent in it:
                        try:
                            if not agent_ent.is_dir():
                                continue
                            sdir = Path(agent_ent.path) / "sessions"
                            if not sdir.is_dir():
                                continue
                            with os.scandir(sdir) as sit:
                                for sf in sit:
                                    try:
                                        if sf.is_symlink() or not sf.name.endswith(".jsonl") or not sf.is_file(follow_symlinks=False):
                                            continue
                                        st = sf.stat(follow_symlinks=False)
                                        if st.st_mtime < file_mtime_cut:
                                            continue
                                        session_files.append((st.st_mtime_ns, st.st_size, Path(sf.path)))
                                    except OSError:
                                        continue
                        except OSError:
                            continue
            except OSError:
                continue

        session_files.sort(key=lambda item: item[0], reverse=True)
        for mtime_ns, size, fpath in session_files[:300]:
            for ts, tok, cost in self._parse_openclaw_jsonl(fpath, mtime_ns, size):
                if ts < cutoff_7d or ts > now_epoch + 300:
                    continue
                out["used_7d_tokens"] += tok
                out["requests_7d"] += 1
                out["estimated_cost_7d_usd"] += cost
                if out["oldest_7d"] is None or ts < out["oldest_7d"]:
                    out["oldest_7d"] = ts
                if ts >= cutoff_5h:
                    out["used_5h_tokens"] += tok
                    out["requests_5h"] += 1
                    out["estimated_cost_5h_usd"] += cost
                    if out["oldest_5h"] is None or ts < out["oldest_5h"]:
                        out["oldest_5h"] = ts

        if out["used_7d_tokens"] > 0 or out["requests_7d"] > 0:
            out["has_telemetry_data"] = True
        return out

    def _collect_local_telemetry(self, now_epoch):
        home = self._resolve_home()
        env = self._resolve_env()
        collectors = (
            ("codex", self._collect_codex),
            ("claude", self._collect_claude),
            ("hermes", self._collect_hermes),
            ("opencode", self._collect_opencode),
            ("antigravity", self._collect_antigravity),
            ("openclaw", self._collect_openclaw),
        )
        telemetry = {}
        for sub_id, fn in collectors:
            try:
                telemetry[sub_id] = fn(home, env, now_epoch)
            except Exception:
                telemetry[sub_id] = self._empty_local_telemetry()
        return telemetry

    @staticmethod
    def _match_ledger_row(row):
        # Match by provider/model priority first (upstream_name -> model -> alias -> agent)
        # so an agent like `hermes` calling `deepseek-chat` attributes usage to DeepSeek.
        for raw in (
            row["upstream_name"] or "",
            row["model"] or "",
            row["alias"] or "",
            row["agent"] or "",
        ):
            field = str(raw).strip().lower()
            if not field:
                continue
            for spec in BUILTIN_SUBSCRIPTIONS:
                if any(kw in field for kw in spec["match_keywords"]):
                    return spec["id"]
        # Fall back to normalized upstream_name or alias if non-empty
        for raw in (row["upstream_name"], row["alias"]):
            if isinstance(raw, str) and raw.strip():
                return _canonical_sub_id(raw)
        return None

    # ------------------------------------------------------------------
    # Layer 3: Custom Owner Plan Configuration (.relay/allowances.json)
    # ------------------------------------------------------------------

    def upsert_plan(self, data):
        """Create, update, or remove a custom subscription plan in .relay/allowances.json."""
        if not isinstance(data, dict):
            raise Fault(400, "计划配置须为 JSON 对象")
        allowed_fields = {
            "id", "name", "provider", "category", "unit",
            "warning_pct", "critical_pct",
            "limit_5h", "limit_7d", "limit_monthly",
            "windows", "delete", "remove",
        }
        if data.keys() - allowed_fields:
            raise Fault(400, "计划配置包含未允许字段")

        raw_id = data.get("id")
        if not isinstance(raw_id, str) or not SUB_ID_RE.fullmatch(raw_id.strip().lower()):
            raise Fault(400, "订阅 id 须为 1-48 位小写字母、数字、连字符或下划线")
        sub_id = raw_id.strip().lower()

        if data.get("delete") is True or data.get("remove") is True:
            with self._lock:
                store_data = self._read_store()
                existed = store_data["plans"].pop(sub_id, None) is not None
                self._save_store(store_data)
            snap = self.snapshot()
            return {"ok": True, "deleted": existed, "id": sub_id, **snap}

        builtin = BUILTIN_BY_ID.get(sub_id)
        name = _clean_text(data["name"], "name", 64) if "name" in data and data["name"] is not None else (
            builtin["name"] if builtin else sub_id
        )
        provider = (
            _clean_text(data["provider"], "provider", 48).lower()
            if "provider" in data and data["provider"] is not None
            else (builtin["provider"] if builtin else sub_id)
        )
        category = data.get("category") or (builtin["category"] if builtin else "api")
        if category not in VALID_CATEGORIES:
            raise Fault(400, f"category 须属于 {sorted(VALID_CATEGORIES)}")

        default_unit = data.get("unit") or "tokens"
        if default_unit not in VALID_UNITS or default_unit == "pct":
            raise Fault(400, "unit 须为 tokens、usd 或 requests")

        warning_pct = data.get("warning_pct", DEFAULT_WARNING_PCT)
        critical_pct = data.get("critical_pct", DEFAULT_CRITICAL_PCT)
        if (
            isinstance(warning_pct, bool)
            or isinstance(critical_pct, bool)
            or not isinstance(warning_pct, (int, float))
            or not isinstance(critical_pct, (int, float))
            or not math.isfinite(warning_pct)
            or not math.isfinite(critical_pct)
        ):
            raise Fault(400, "告警阈值须为有限数字")
        try:
            warning_pct = int(round(warning_pct))
            critical_pct = int(round(critical_pct))
        except (TypeError, ValueError, OverflowError):
            raise Fault(400, "告警阈值须为有限数字") from None
        if not (1 <= warning_pct <= 99) or not (warning_pct <= critical_pct <= 100):
            raise Fault(400, "告警阈值须满足 1 <= warning_pct <= critical_pct <= 100")

        windows = {}
        for label, key in (("5h", "limit_5h"), ("7d", "limit_7d"), ("monthly", "limit_monthly")):
            if key in data and data[key] is not None:
                val = _parse_float(data[key])
                if val is None or val <= 0:
                    raise Fault(400, f"{key} 须为正数")
                windows[label] = {
                    "limit": round(val, 4) if default_unit == "usd" else int(round(val)),
                    "unit": default_unit,
                }

        raw_windows = data.get("windows")
        if raw_windows is not None:
            items = []
            if isinstance(raw_windows, list):
                items = raw_windows
            elif isinstance(raw_windows, dict):
                for k, v in raw_windows.items():
                    if isinstance(v, dict):
                        items.append({"label": k, **v})
                    else:
                        items.append({"label": k, "limit": v})
            else:
                raise Fault(400, "windows 须为列表或对象")
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    raise Fault(400, f"windows[{idx}] 须为对象")
                label = str(item.get("label") or "").strip().lower()
                if label not in VALID_WINDOW_LABELS:
                    raise Fault(400, f"windows[{idx}].label 须为 5h、7d 或 monthly")
                unit = str(item.get("unit") or default_unit).strip().lower()
                if unit not in VALID_UNITS or unit == "pct":
                    raise Fault(400, f"windows[{idx}].unit 须为 tokens、usd 或 requests")
                limit_val = _parse_float(item.get("limit"))
                if limit_val is None or limit_val <= 0:
                    raise Fault(400, f"windows[{idx}].limit 须为正数")
                win_entry = {
                    "limit": round(limit_val, 4) if unit == "usd" else int(round(limit_val)),
                    "unit": unit,
                }
                if "used" in item and item["used"] is not None:
                    used_val = _parse_float(item["used"])
                    if used_val is None or used_val < 0:
                        raise Fault(400, f"windows[{idx}].used 不能为负数")
                    win_entry["used"] = round(used_val, 4) if unit == "usd" else int(round(used_val))
                windows[label] = win_entry

        if not windows:
            raise Fault(400, "请至少配置一个 5h、7d 或 monthly 额度上限")

        plan = {
            "id": sub_id,
            "name": name,
            "provider": provider,
            "category": category,
            "unit": default_unit,
            "warning_pct": warning_pct,
            "critical_pct": critical_pct,
            "windows": windows,
            "updated_at": _utc_iso(self._now()),
        }
        with self._lock:
            store_data = self._read_store()
            store_data["plans"][sub_id] = plan
            self._save_store(store_data)
        snap = self.snapshot()
        return {"ok": True, "plan": plan, **snap}

    # ------------------------------------------------------------------
    # Unified Snapshot Aggregation
    # ------------------------------------------------------------------

    def snapshot(self, *, now=None):
        """Build the unified multi-layer allowances payload for GET /api/allowances."""
        now_epoch = self._now() if now is None else float(now)
        with self._lock:
            store_data = self._read_store()
            local_scan_enabled = bool(store_data.get("local_scan_enabled", True))
            plans = store_data.get("plans", {})
            headers_map = dict(store_data.get("headers", {}))
            for k, mem_val in self._header_cache.items():
                disk_val = headers_map.get(k)
                if not isinstance(disk_val, dict) or (
                    float(mem_val.get("recorded_at", 0)) >= float(disk_val.get("recorded_at", 0))
                ):
                    headers_map[k] = mem_val

        # Read-only local CLI probes extract strictly numeric counters & timestamps (zero credentials, zero message text).
        # Skipped completely when local_scan_enabled is False in .relay/allowances.json.
        if local_scan_enabled:
            detected_map = self._probe_local_presence()
            local_map = self._collect_local_telemetry(now_epoch)
        else:
            detected_map = {}
            local_map = {}
        ledger_map = self._read_ledger_consumption(now_epoch)

        ordered_ids = [spec["id"] for spec in BUILTIN_SUBSCRIPTIONS]
        for extra_id in sorted(set(plans) | set(headers_map) | set(ledger_map)):
            if extra_id not in ordered_ids and SUB_ID_RE.fullmatch(str(extra_id)):
                ordered_ids.append(extra_id)

        subscriptions = []
        warning_count = 0
        critical_count = 0
        ok_count = 0
        detected_count = 0
        active_usage_count = 0

        for sub_id in ordered_ids:
            builtin = BUILTIN_BY_ID.get(sub_id)
            plan = plans.get(sub_id) if isinstance(plans.get(sub_id), dict) else None
            header_rec = headers_map.get(sub_id) if isinstance(headers_map.get(sub_id), dict) else None
            ledger_rec = ledger_map.get(sub_id)
            local_rec = local_map.get(sub_id)

            name = (plan.get("name") if plan else None) or (builtin["name"] if builtin else sub_id)
            provider = (
                (plan.get("provider") if plan else None)
                or (header_rec.get("provider") if header_rec else None)
                or (builtin["provider"] if builtin else sub_id)
            )
            category = (plan.get("category") if plan else None) or (builtin["category"] if builtin else "api")
            warning_pct = int(plan.get("warning_pct", DEFAULT_WARNING_PCT)) if plan else DEFAULT_WARNING_PCT
            critical_pct = int(plan.get("critical_pct", DEFAULT_CRITICAL_PCT)) if plan else DEFAULT_CRITICAL_PCT

            # Active fresh header windows (discard stale headers whose reset already passed > 1h ago).
            fresh_header_windows = []
            if header_rec and isinstance(header_rec.get("windows"), list):
                for hw in header_rec["windows"]:
                    if not isinstance(hw, dict):
                        continue
                    reset_ep = _parse_float(hw.get("resets_at_epoch"))
                    if reset_ep is not None and reset_ep < now_epoch - 3600:
                        continue
                    fresh_header_windows.append(hw)

            local_rate_limits = list(local_rec.get("rate_limits", ())) if local_rec else []
            active_local_rl = [w for w in local_rate_limits if not w.get("expired")]
            expired_local_rl = [w for w in local_rate_limits if w.get("expired")]
            local_has_data = bool(local_rec and local_rec.get("has_telemetry_data"))

            detected = bool(
                detected_map.get(sub_id, False)
                or bool(fresh_header_windows)
                or bool(ledger_rec)
                or bool(plan)
                or local_has_data
                or bool(local_rate_limits)
            )
            if detected:
                detected_count += 1

            # Aggregate 5h/7d token, request, cost & conversation totals across local + ledger.
            ledger_5h_tok = int((ledger_rec.get("5h") or {}).get("tokens", 0)) if ledger_rec else 0
            ledger_7d_tok = int((ledger_rec.get("7d") or {}).get("tokens", 0)) if ledger_rec else 0
            ledger_5h_req = int((ledger_rec.get("5h") or {}).get("requests", 0)) if ledger_rec else 0
            ledger_7d_req = int((ledger_rec.get("7d") or {}).get("requests", 0)) if ledger_rec else 0
            ledger_5h_usd = float((ledger_rec.get("5h") or {}).get("usd", 0.0)) if ledger_rec else 0.0
            ledger_7d_usd = float((ledger_rec.get("7d") or {}).get("usd", 0.0)) if ledger_rec else 0.0

            local_5h_tok = int(local_rec.get("used_5h_tokens", 0)) if local_rec else 0
            local_7d_tok = int(local_rec.get("used_7d_tokens", 0)) if local_rec else 0
            local_5h_req = int(local_rec.get("requests_5h", 0)) if local_rec else 0
            local_7d_req = int(local_rec.get("requests_7d", 0)) if local_rec else 0
            local_5h_usd = float(local_rec.get("estimated_cost_5h_usd", 0.0)) if local_rec else 0.0
            local_7d_usd = float(local_rec.get("estimated_cost_7d_usd", 0.0)) if local_rec else 0.0

            used_5h_tokens = max(ledger_5h_tok, local_5h_tok)
            used_7d_tokens = max(ledger_7d_tok, local_7d_tok)
            requests_5h = max(ledger_5h_req, local_5h_req)
            requests_7d = max(ledger_7d_req, local_7d_req)
            cost_5h_val = max(ledger_5h_usd, local_5h_usd)
            cost_7d_val = max(ledger_7d_usd, local_7d_usd)
            estimated_cost_7d_usd = round(cost_7d_val, 4) if cost_7d_val > 0.0 else None

            conversations_total = int(local_rec.get("conversations_total", 0)) if local_rec else 0
            conversations_7d = int(local_rec.get("conversations_7d", 0)) if local_rec else 0
            conversations_running = int(local_rec.get("conversations_running", 0)) if local_rec else 0

            windows_by_label = {}
            plan_windows = plan.get("windows", {}) if plan and isinstance(plan.get("windows"), dict) else {}
            labels_to_build = []
            for lbl in ("5h", "7d", "monthly"):
                if lbl in plan_windows or (lbl in ("5h", "7d") and (ledger_rec or detected or local_has_data)):
                    labels_to_build.append(lbl)

            # Layer 2 (ledger + local usage baseline) + Layer 3 (plan caps)
            for lbl in labels_to_build:
                p_win = plan_windows.get(lbl) if isinstance(plan_windows.get(lbl), dict) else None
                unit = (p_win.get("unit") if p_win else None) or (plan.get("unit") if plan else "tokens")
                limit = p_win.get("limit") if p_win else None
                l_win = ledger_rec.get(lbl) if ledger_rec else None
                if l_win:
                    ledger_used = l_win.get(unit, l_win.get("tokens", 0))
                    ledger_oldest = l_win.get("oldest")
                else:
                    ledger_used = 0.0 if unit == "usd" else 0
                    ledger_oldest = None

                if lbl == "5h":
                    if unit == "usd":
                        local_used = local_5h_usd
                    elif unit == "requests":
                        local_used = local_5h_req
                    else:
                        local_used = local_5h_tok
                    local_oldest = local_rec.get("oldest_5h") if local_rec else None
                elif lbl == "7d":
                    if unit == "usd":
                        local_used = local_7d_usd
                    elif unit == "requests":
                        local_used = local_7d_req
                    else:
                        local_used = local_7d_tok
                    local_oldest = local_rec.get("oldest_7d") if local_rec else None
                else:
                    local_used = 0.0 if unit == "usd" else 0
                    local_oldest = None

                combined_used = max(float(ledger_used), float(local_used))
                plan_used = p_win.get("used") if p_win and "used" in p_win else None
                used = plan_used if (plan_used is not None and (combined_used == 0 or plan_used > combined_used)) else combined_used
                oldest_candidates = [ep for ep in (ledger_oldest, local_oldest) if ep is not None]
                oldest_ep = min(oldest_candidates) if oldest_candidates else None
                win_sec = WINDOW_SECONDS[lbl]
                reset_ep = (oldest_ep + win_sec) if oldest_ep is not None else (now_epoch + win_sec)
                resets_at_int = int(round(reset_ep))
                resets_in_s = max(0, int(round(reset_ep - now_epoch)))
                expired = bool(reset_ep <= now_epoch)
                remaining_pct = (
                    round(max(0.0, min(100.0, (1.0 - float(used) / float(limit)) * 100.0)), 1)
                    if limit is not None and limit > 0
                    else None
                )
                pace_delta = _compute_pace_delta(used, limit, resets_in_s, win_sec)
                windows_by_label[lbl] = {
                    "label": lbl,
                    "used": round(float(used), 4) if unit == "usd" else int(round(float(used))),
                    "limit": (round(float(limit), 4) if unit == "usd" else int(round(float(limit)))) if limit is not None else None,
                    "unit": unit,
                    "remaining_pct": remaining_pct,
                    "resets_at": resets_at_int,
                    "resets_in_s": resets_in_s,
                    "pace_delta_pct": pace_delta,
                    "expired": expired,
                }

            # Local server-reported rate limits (e.g. Codex session token_count rate_limits)
            for rlw in active_local_rl:
                lbl = rlw["label"]
                if lbl in plan_windows:
                    continue
                used_pct = float(rlw["used_pct"])
                win_sec = int(rlw.get("window_seconds") or WINDOW_SECONDS[lbl])
                res_int = rlw.get("resets_at")
                reset_ep = float(res_int) if res_int is not None else (now_epoch + win_sec)
                resets_in_s = max(0, int(round(reset_ep - now_epoch)))
                remaining_pct = round(max(0.0, min(100.0, 100.0 - used_pct)), 1)
                pace_delta = _compute_pace_delta(used_pct, 100.0, resets_in_s, win_sec)
                windows_by_label[lbl] = {
                    "label": lbl,
                    "used": round(used_pct, 1),
                    "limit": 100.0,
                    "unit": "pct",
                    "remaining_pct": remaining_pct,
                    "resets_at": int(round(reset_ep)),
                    "resets_in_s": resets_in_s,
                    "pace_delta_pct": pace_delta,
                    "expired": False,
                }

            # Expired local rate limits: NEVER present as active live %, flag expired=True & keep token counts.
            for rlw in expired_local_rl:
                lbl = rlw["label"]
                if lbl in plan_windows:
                    continue
                existing = windows_by_label.get(lbl)
                tok_used = used_5h_tokens if lbl == "5h" else used_7d_tokens
                windows_by_label[lbl] = {
                    "label": lbl,
                    "used": existing["used"] if existing else tok_used,
                    "limit": None,
                    "unit": "tokens",
                    "remaining_pct": None,
                    "resets_at": rlw.get("resets_at"),
                    "resets_in_s": 0,
                    "pace_delta_pct": None,
                    "expired": True,
                }

            # Layer 1 (fresh passive headers override matching labels as highest-fidelity source)
            if fresh_header_windows:
                for hw in fresh_header_windows:
                    lbl = str(hw.get("label") or "5h")
                    if lbl not in VALID_WINDOW_LABELS:
                        lbl = "5h"
                    unit = str(hw.get("unit") or "tokens")
                    used = hw.get("used", 0)
                    limit = hw.get("limit")
                    reset_ep = float(hw.get("resets_at_epoch") or (now_epoch + WINDOW_SECONDS[lbl]))
                    win_sec = int(hw.get("window_seconds") or WINDOW_SECONDS[lbl])
                    resets_in_s = max(0, int(round(reset_ep - now_epoch)))
                    expired = bool(reset_ep <= now_epoch)
                    remaining_pct = (
                        round(max(0.0, min(100.0, (1.0 - float(used) / float(limit)) * 100.0)), 1)
                        if limit is not None and limit > 0
                        else None
                    )
                    pace_delta = _compute_pace_delta(used, limit, resets_in_s, win_sec)
                    windows_by_label[lbl] = {
                        "label": lbl,
                        "used": round(float(used), 4) if unit in {"usd", "pct"} else int(round(float(used))),
                        "limit": (
                            round(float(limit), 4) if unit in {"usd", "pct"} else int(round(float(limit)))
                        ) if limit is not None else None,
                        "unit": unit,
                        "remaining_pct": remaining_pct,
                        "resets_at": int(round(reset_ep)),
                        "resets_in_s": resets_in_s,
                        "pace_delta_pct": pace_delta,
                        "expired": expired,
                    }

            windows = [windows_by_label[lbl] for lbl in ("5h", "7d", "monthly") if lbl in windows_by_label]

            # Determine backward-compatible `source` and exact v3.2 `telemetry_source`.
            if fresh_header_windows:
                source = "header"
                telemetry_source = "gateway_header"
            elif active_local_rl:
                source = "plan" if plan else "local"
                telemetry_source = "local_rate_limit"
            elif local_has_data:
                source = "plan" if plan else "local"
                telemetry_source = "local_usage"
            elif ledger_rec:
                source = "plan" if plan else "ledger"
                telemetry_source = "gateway_ledger"
            else:
                source = "plan" if plan else "probe"
                telemetry_source = "probe"

            if fresh_header_windows:
                rate_limit_expired = all(
                    bool((_parse_float(hw.get("resets_at_epoch")) or (now_epoch + 1.0)) <= now_epoch)
                    for hw in fresh_header_windows
                )
            else:
                rate_limit_expired = bool(local_rec and local_rec.get("rate_limit_expired"))

            # Compute status & actionable alerts (skipping expired windows!).
            alerts = []
            has_limit = False
            sub_status = "unknown"
            for w in windows:
                if w.get("expired"):
                    continue
                if w["limit"] is None or w["limit"] <= 0 or w["remaining_pct"] is None:
                    continue
                has_limit = True
                used_pct = round(100.0 - w["remaining_pct"], 1)
                if used_pct >= critical_pct:
                    sub_status = "critical"
                    alerts.append(f"{w['label']} quota critical: {used_pct:.1f}% used (>= {critical_pct}%)")
                elif used_pct >= warning_pct:
                    if sub_status != "critical":
                        sub_status = "warning"
                    alerts.append(f"{w['label']} quota warning: {used_pct:.1f}% used (>= {warning_pct}%)")
                elif sub_status == "unknown":
                    sub_status = "ok"
                if w["pace_delta_pct"] is not None and w["pace_delta_pct"] >= 25.0 and used_pct >= 50.0:
                    alerts.append(f"{w['label']} burn pace +{w['pace_delta_pct']:.1f}% ahead of even burn")

            if not has_limit:
                sub_status = "unknown"

            if sub_status == "critical":
                critical_count += 1
            elif sub_status == "warning":
                warning_count += 1
            elif sub_status == "ok":
                ok_count += 1

            has_real_usage = bool(
                has_limit
                or used_5h_tokens > 0
                or used_7d_tokens > 0
                or requests_7d > 0
                or conversations_total > 0
            )
            if has_real_usage:
                active_usage_count += 1

            # Determine top-level resets_at (epoch seconds of highest-priority active window, or None).
            top_resets_at = None
            label_rank = {"5h": 0, "7d": 1, "monthly": 2}
            active_capped = [
                (100.0 - float(w["remaining_pct"]), -label_rank.get(w["label"], 9), w)
                for w in windows
                if not w.get("expired") and w["limit"] is not None and w["limit"] > 0 and w["remaining_pct"] is not None
            ]
            if active_capped:
                active_capped.sort(reverse=True)
                top_resets_at = active_capped[0][2].get("resets_at")
            elif has_real_usage:
                for w in windows:
                    if not w.get("expired") and w.get("used", 0) and w.get("resets_at") is not None:
                        top_resets_at = w["resets_at"]
                        break

            display_summary = _format_display_summary(
                windows=windows,
                used_5h_tokens=used_5h_tokens,
                used_7d_tokens=used_7d_tokens,
                requests_7d=requests_7d,
                conversations_total=conversations_total,
                detected=detected,
            )

            sub_payload = {
                "id": sub_id,
                "name": name,
                "provider": provider,
                "category": category,
                "detected": detected,
                "status": sub_status,
                "windows": windows,
                "source": source,
                "telemetry_source": telemetry_source,
                "used_5h_tokens": used_5h_tokens,
                "used_7d_tokens": used_7d_tokens,
                "requests_7d": requests_7d,
                "estimated_cost_7d_usd": estimated_cost_7d_usd,
                "resets_at": top_resets_at,
                "rate_limit_expired": rate_limit_expired,
                "has_real_usage": has_real_usage,
                "display_summary": display_summary,
                "warning_pct": warning_pct,
                "critical_pct": critical_pct,
                "alerts": alerts,
            }
            if local_rec and local_rec.get("plan_type"):
                sub_payload["plan_type"] = local_rec["plan_type"]
            if local_rec and local_rec.get("credits") is not None:
                sub_payload["credits"] = local_rec["credits"]
            if conversations_total > 0 or sub_id == "antigravity":
                sub_payload["conversations_total"] = conversations_total
                sub_payload["conversations_7d"] = conversations_7d
                sub_payload["conversations_running"] = conversations_running
            if (sub_id == "codex" and telemetry_source == "local_rate_limit"
                    and any(w["label"] not in plan_windows for w in active_local_rl)):
                sub_payload["rate_limit_reported_at"] = local_rec.get("rate_limit_reported_at")
            subscriptions.append(sub_payload)

        return {
            "updated_at": _utc_iso(now_epoch),
            "local_scan_enabled": local_scan_enabled,
            "summary": {
                "total_subscriptions": len(subscriptions),
                "detected_count": detected_count,
                "active_usage_count": active_usage_count,
                "ok_count": ok_count,
                "warning_count": warning_count,
                "critical_count": critical_count,
            },
            "subscriptions": subscriptions,
        }


# ---------------------------------------------------------------------------
# Module-level passive header helper & HTTP router for desk/server.py
# ---------------------------------------------------------------------------

_DEFAULT_ENGINES_LOCK = threading.Lock()
_ENGINES_BY_STATE = {}


def get_engine(state):
    resolved = Path(state).resolve()
    with _DEFAULT_ENGINES_LOCK:
        engine = _ENGINES_BY_STATE.get(resolved)
        if engine is None:
            engine = AllowancesEngine(resolved)
            _ENGINES_BY_STATE[resolved] = engine
        return engine


def record_headers(provider, headers, alias=None, *, state=None, now=None):
    """Module-level passive header ingestion helper for local model gateway callers."""
    target_state = Path(state) if state is not None else Path(".relay")
    engine = get_engine(target_state)
    entry = engine.record_headers(provider, headers, alias=alias, now=now)
    if entry is not None:
        _emit_allowance_event(None, "allowance.updated", {"id": entry["id"], "source": "header"})
    return entry


def _emit_allowance_event(server, event_type, payload):
    try:
        bus = getattr(server, "event_bus", None) if server is not None else None
        if bus is not None:
            bus.publish(event_type, payload, owner_only=True)
        else:
            from . import event_bus
            event_bus.publish(event_type, payload, owner_only=True)
    except Exception:
        pass


def handle(server, actor, method, path, data, query=""):
    """Dispatch owner-only /api/allowances* HTTP endpoints."""
    server.store.check_access(actor)
    if server.worker_only or actor != server.store.owner_id:
        raise Fault(403, "订阅额度监控仅面向本机机主")

    engine = getattr(server, "allowances", None)
    if engine is None:
        engine = get_engine(server.state)
        server.allowances = engine

    if path == "/api/allowances":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询订阅额度")
        return engine.snapshot()

    if path == "/api/allowances/refresh":
        if method != "POST":
            raise Fault(405, "仅支持 POST 刷新订阅额度")
        snap = engine.snapshot()
        collector = getattr(server, "live_telemetry", None)
        if collector is not None:
            collector.invalidate_allowances()
        _emit_allowance_event(server, "allowance.updated", {
            "source": "refresh",
            "summary": snap["summary"],
        })
        if snap["summary"]["critical_count"] > 0:
            _emit_allowance_event(server, "allowance.critical", {"summary": snap["summary"]})
        elif snap["summary"]["warning_count"] > 0:
            _emit_allowance_event(server, "allowance.warning", {"summary": snap["summary"]})
        return snap

    if path == "/api/allowances/settings":
        if method == "GET":
            return {
                "ok": True,
                **engine.get_settings(),
                "transparency_note": "本机只读额度统计仅提取本机客户端日志中的纯数值与时间戳，零凭据、零对话正文、零网络外传。",
            }
        if method in ("POST", "PUT"):
            result = engine.update_settings(data)
            _emit_allowance_event(server, "allowance.updated", {
                "source": "settings",
                "local_scan_enabled": result["local_scan_enabled"],
                "summary": result["summary"],
            })
            return result
        raise Fault(405, "仅支持 GET、POST 或 PUT 读写本机额度统计设置")

    if path == "/api/allowances/plans":
        if method != "POST":
            raise Fault(405, "仅支持 POST 配置订阅额度计划")
        result = engine.upsert_plan(data)
        _emit_allowance_event(server, "allowance.updated", {
            "source": "plan",
            "id": result.get("id") or (result.get("plan") or {}).get("id"),
            "summary": result["summary"],
        })
        return result

    raise Fault(404, "找不到该订阅额度接口路径")
