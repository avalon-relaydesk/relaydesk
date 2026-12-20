"""Zero-dependency local privacy detection & reversible pseudonymization engine (L1 + L2 abstraction).

Implements:
- L1 deterministic detection combining `desk.public_text.PRIVATE_MATERIAL`, `desk.vault._DLP_RULES`,
  high-precision Gitleaks rules, structured Chinese/international PII (11-digit CN mobile,
  18-digit CN ID with ISO 7064 MOD 11-2 checksum, bank card with Luhn + IIN check, email),
  private IP / internal hostnames, host absolute paths, context-gated Shannon entropy secrets,
  and user-defined allowlist/denylist.
- Protocol-safe content-field whitelist scanning across OpenAI Chat, Anthropic Messages,
  OpenAI Responses, and Google Gemini payloads (strictly skipping `id`, `tool_call_id`,
  `tool_use_id`, `call_id`, `model`, `role`, `type`, `name`, `finish_reason`, etc.).
- Semantic deterministic placeholders (`{{SECRET_<8hex>}}`, `{{PII_PHONE_<8hex>}}`, etc.)
  using a persistent local 0600 HMAC seed + `session_scope` to preserve multi-turn Prompt Cache.
- Thread-safe SHA-256 content-addressed LRU span cache (stores span offsets/metadata only;
  never retains plaintext secrets in global cache memory).
- Unified pluggable `PiiDetectorBackend` abstraction with timeout control and configurable
  `fail_mode` (`"open"` degrades to L1, `"closed"` raises `PrivacyBackendError`).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import atexit
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from datetime import date
import errno
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from typing import Any

from .fs_compat import atomic_write_text, ensure_private_dir, ensure_private_file_permissions


RULES_VERSION = "l1-v2.0"

PLACEHOLDER_TAGS: tuple[str, ...] = (
    "SECRET",
    "PII_PHONE",
    "PII_ID",
    "PII_CARD",
    "PII_EMAIL",
    "PII_PERSON",
    "PII_ADDRESS",
    "PII_CUSTOM",
)
_PLACEHOLDER_TAG_SET = frozenset(PLACEHOLDER_TAGS)
_MAX_PLACEHOLDER_LEN = max(len(f"{{{{{tag}_01234567}}}}") for tag in PLACEHOLDER_TAGS)

PLACEHOLDER_RE = re.compile(
    r"\{\{(?:SECRET|PII_(?:PHONE|ID|CARD|EMAIL|PERSON|ADDRESS|CUSTOM))_[0-9a-f]{8}\}\}"
)

DEFAULT_CATEGORIES: dict[str, bool] = {
    "secrets": True,
    "paths": True,
    "network": True,
    "phone": True,
    "id_card": True,
    "bank_card": True,
    "email": True,
    "person": True,
    "address": True,
    "custom": True,
}

# Category aliases accepted from UI/config for ergonomic configuration.
_CATEGORY_ALIASES: dict[str, str] = {
    "secret": "secrets",
    "credentials": "secrets",
    "credential": "secrets",
    "path": "paths",
    "host_path": "paths",
    "ip": "network",
    "internal": "network",
    "internal_net": "network",
    "intranet": "network",
    "mobile": "phone",
    "cn_phone": "phone",
    "id": "id_card",
    "cn_id": "id_card",
    "card": "bank_card",
    "credit_card": "bank_card",
    "mail": "email",
    "name": "person",
    "addr": "address",
    "denylist": "custom",
}

# Protocol structure & metadata keys that MUST NEVER be scanned or masked.
SKIP_PROTOCOL_KEYS: frozenset[str] = frozenset({
    "id",
    "tool_call_id",
    "tool_use_id",
    "call_id",
    "item_id",
    "response_id",
    "previous_response_id",
    "conversation_id",
    "model",
    "role",
    "type",
    "name",
    "finish_reason",
    "stop_reason",
    "stop_sequence",
    "object",
    "created",
    "created_at",
    "status",
    "index",
    "output_index",
    "content_index",
    "stream",
    "stream_options",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "temperature",
    "top_p",
    "top_k",
    "n",
    "seed",
    "user",
    "service_tier",
    "reasoning_effort",
    "store",
    "parallel_tool_calls",
    "tool_choice",
    "tools",
    "toolConfig",
    "tool_config",
    "generationConfig",
    "generation_config",
    "safetySettings",
    "safety_settings",
    "signature",
    "thinking_signature",
    "reasoning_opaque",
    "thoughtSignature",
    "thought_signature",
    "encrypted_content",
    "cache_control",
    "mime_type",
    "mimeType",
    "media_type",
    "encoding",
    "format",
    "is_error",
    "thought",
    "usage",
    "usageMetadata",
    "logprobs",
    "top_logprobs",
    "metadata",
    "include",
})

# Valid GB/T 2260 2-digit Chinese province/region codes for 18-digit national IDs.
_CN_ID_PROVINCES: frozenset[str] = frozenset({
    "11", "12", "13", "14", "15",
    "21", "22", "23",
    "31", "32", "33", "34", "35", "36", "37",
    "41", "42", "43", "44", "45", "46",
    "50", "51", "52", "53", "54",
    "61", "62", "63", "64", "65",
    "71", "81", "82", "91",
})
_CN_ID_WEIGHTS: tuple[int, ...] = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_CN_ID_CHECK_MAP = "10X98765432"

_NON_SECRET_LITERAL_VALUES: frozenset[str] = frozenset({
    "",
    "null",
    "none",
    "nil",
    "true",
    "false",
    "undefined",
    "nan",
    "redacted",
    "[redacted]",
    "<redacted>",
    "***",
    "****",
    "******",
    "********",
    "...",
    "changeme",
    "your_api_key",
    "your-api-key",
    "example",
    "placeholder",
})


class PrivacyEngineError(Exception):
    """Base error raised by the privacy engine."""


class PrivacyBackendError(PrivacyEngineError):
    """Raised when an L2 detector backend fails or times out under fail-closed mode."""


class PrivacyBlockedError(PrivacyEngineError):
    """Raised when `mode == 'block'` detects sensitive material."""

    def __init__(self, message: str, *, spans: list[PiiSpan] | None = None):
        super().__init__(message)
        self.spans = list(spans or [])


@dataclass(frozen=True)
class PiiSpan:
    """Detected sensitive span within a single string."""

    start: int
    end: int
    entity_type: str
    rule: str
    text: str = ""
    confidence: float = 1.0
    source: str = "l1"


@dataclass(frozen=True)
class _CachedSpanMeta:
    """Plaintext-free span representation stored in the global SHA-256 LRU cache."""

    start: int
    end: int
    entity_type: str
    rule: str
    confidence: float
    source: str


class PiiDetectorBackend(ABC):
    """Unified interface for pluggable L2 local PII detection backends (ONNX, Ollama, pf-serve)."""

    @abstractmethod
    def detect(self, text: str, custom_labels: list[str] | None = None) -> list[PiiSpan]:
        """Detect sensitive spans in `text` and return character-offset `PiiSpan` items."""

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """Return structured health status without leaking credentials or user text."""

    @abstractmethod
    def info(self) -> dict[str, Any]:
        """Return backend descriptor metadata (name, model_id, supports_custom_labels, etc.)."""

    def close(self) -> None:
        """Optional resource cleanup hook."""


# ---------------------------------------------------------------------------
# Placeholder Partial-Tail Helper (for SSE streaming buffers)
# ---------------------------------------------------------------------------

def find_partial_placeholder_tail(text: str) -> int | None:
    """Return the start index of a trailing incomplete `{{<TAG>_<hex>}}` prefix, or None.

    Checks only the last `_MAX_PLACEHOLDER_LEN` characters so it runs in O(1) time and
    safely handles preceding JSON braces like `{"path": "{{SECRET_a1`.
    """
    if not text or "{" not in text:
        return None
    n = len(text)
    window_start = max(0, n - _MAX_PLACEHOLDER_LEN)
    pos = text.find("{", window_start)
    while pos != -1:
        tail = text[pos:]
        if tail == "{" or tail == "{{":
            return pos
        if tail.startswith("{{"):
            rest = tail[2:]
            for tag in PLACEHOLDER_TAGS:
                prefix = tag + "_"
                if prefix.startswith(rest):
                    return pos
                if rest.startswith(prefix):
                    after = rest[len(prefix):]
                    alen = len(after)
                    if alen <= 8 and all(ch in "0123456789abcdef" for ch in after):
                        return pos
                    if alen == 9 and after[8] == "}" and all(ch in "0123456789abcdef" for ch in after[:8]):
                        return pos
        pos = text.find("{", pos + 1)
    return None


def normalize_entity_type(raw: str) -> str:
    """Map arbitrary L1/L2 entity labels into one of the canonical semantic placeholder tags."""
    key = str(raw or "").strip().upper().replace("-", "_").replace(" ", "_")
    if key in _PLACEHOLDER_TAG_SET:
        return key
    if key.startswith("B_") or key.startswith("I_") or key.startswith("E_") or key.startswith("S_"):
        key = key[2:]
    if key in _PLACEHOLDER_TAG_SET:
        return key
    mapping = {
        "PHONE": "PII_PHONE",
        "PHONE_NUMBER": "PII_PHONE",
        "TELEPHONE": "PII_PHONE",
        "TELEPHONENUM": "PII_PHONE",
        "MOBILE": "PII_PHONE",
        "TEL": "PII_PHONE",
        "ID": "PII_ID",
        "ID_CARD": "PII_ID",
        "IDCARD": "PII_ID",
        "IDCARDNUM": "PII_ID",
        "NATIONAL_ID": "PII_ID",
        "ID_NUM": "PII_ID",
        "SSN": "PII_ID",
        "SOCIALNUM": "PII_ID",
        "TAXNUM": "PII_ID",
        "PASSPORT": "PII_ID",
        "DRIVER_LICENSE": "PII_ID",
        "DRIVERLICENSENUM": "PII_ID",
        "CARD": "PII_CARD",
        "BANK_CARD": "PII_CARD",
        "CREDIT_CARD": "PII_CARD",
        "CREDIT_CARD_NUMBER": "PII_CARD",
        "CREDITCARDNUMBER": "PII_CARD",
        "BANK_ACCOUNT": "PII_CARD",
        "ACCOUNTNUM": "PII_CARD",
        "IBAN": "PII_CARD",
        "EMAIL": "PII_EMAIL",
        "EMAIL_ADDRESS": "PII_EMAIL",
        "PERSON": "PII_PERSON",
        "PER": "PII_PERSON",
        "NAME": "PII_PERSON",
        "FULL_NAME": "PII_PERSON",
        "GIVENNAME": "PII_PERSON",
        "SURNAME": "PII_PERSON",
        "FIRSTNAME": "PII_PERSON",
        "LASTNAME": "PII_PERSON",
        "USERNAME": "PII_PERSON",
        "ADDRESS": "PII_ADDRESS",
        "STREET": "PII_ADDRESS",
        "STREET_ADDRESS": "PII_ADDRESS",
        "BUILDINGNUM": "PII_ADDRESS",
        "ZIPCODE": "PII_ADDRESS",
        "LOCATION": "PII_ADDRESS",
        "LOC": "PII_ADDRESS",
        "GPE": "PII_ADDRESS",
        "CITY": "PII_ADDRESS",
        "SECRET": "SECRET",
        "API_KEY": "SECRET",
        "TOKEN": "SECRET",
        "PASSWORD": "SECRET",
        "CREDENTIAL": "SECRET",
        "PRIVATE_KEY": "SECRET",
        "IP": "SECRET",
        "IP_ADDRESS": "SECRET",
        "IPV4": "SECRET",
        "IPV6": "SECRET",
        "CUSTOM": "PII_CUSTOM",
        "ORG": "PII_CUSTOM",
        "ORGANIZATION": "PII_CUSTOM",
        "COMPANY": "PII_CUSTOM",
    }
    return mapping.get(key, "PII_CUSTOM")


# ---------------------------------------------------------------------------
# Deterministic Mathematical & Structural Validators
# ---------------------------------------------------------------------------

def is_valid_cn_id(code: str) -> bool:
    """Validate an 18-digit Chinese national ID using province, calendar date, and ISO 7064 MOD 11-2."""
    if not isinstance(code, str) or len(code) != 18:
        return False
    if not code[:17].isdigit():
        return False
    if code[:2] not in _CN_ID_PROVINCES:
        return False
    try:
        year = int(code[6:10])
        month = int(code[10:12])
        day = int(code[12:14])
        if year < 1900 or year > 2099:
            return False
        date(year, month, day)
    except ValueError:
        return False
    total = sum((ord(code[i]) - 48) * _CN_ID_WEIGHTS[i] for i in range(17))
    expected = _CN_ID_CHECK_MAP[total % 11]
    return code[17].upper() == expected


def luhn_check(digits: str) -> bool:
    """Verify Luhn (mod 10) checksum on an all-digit card number string."""
    if not isinstance(digits, str) or not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return (total % 10) == 0


def _has_known_card_iin(digits: str) -> bool:
    n = len(digits)
    if digits.startswith("62") and 16 <= n <= 19:
        return True  # UnionPay
    if digits.startswith("81") and n == 16:
        return True  # UnionPay 81
    if digits.startswith("4") and n in (13, 16, 19):
        return True  # Visa
    if n == 16:
        p2 = int(digits[:2])
        p4 = int(digits[:4])
        if 51 <= p2 <= 55 or 2221 <= p4 <= 2720:
            return True  # Mastercard
    if n == 15 and digits[:2] in ("34", "37"):
        return True  # Amex
    if 16 <= n <= 19:
        p3 = int(digits[:3])
        p4 = int(digits[:4])
        if digits.startswith("6011") or digits.startswith("65") or 644 <= p3 <= 649:
            return True  # Discover
        if 3528 <= p4 <= 3589:
            return True  # JCB
    if 14 <= n <= 19:
        p3 = int(digits[:3])
        if 300 <= p3 <= 305 or digits[:2] in ("36", "38", "39"):
            return True  # Diners Club
    return False


def is_valid_bank_card(raw: str) -> bool:
    """Validate bank/credit card candidate using separator sanity, card IIN prefix, and Luhn."""
    if not isinstance(raw, str):
        return False
    has_space = " " in raw
    has_dash = "-" in raw
    if has_space and has_dash:
        return False
    if has_space or has_dash:
        sep = " " if has_space else "-"
        groups = raw.split(sep)
        if len(groups) < 3 or len(groups) > 5:
            return False
        if any(not g.isdigit() for g in groups):
            return False
        for g in groups[:-1]:
            if not (4 <= len(g) <= 6):
                return False
        if not (3 <= len(groups[-1]) <= 5):
            return False
    digits = re.sub(r"[ -]", "", raw)
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    if len(set(digits)) <= 1:
        return False
    if not _has_known_card_iin(digits):
        return False
    return luhn_check(digits)


def shannon_entropy(value: str) -> float:
    """Compute Shannon entropy (bits per character) of `value`."""
    if not value:
        return 0.0
    length = len(value)
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    ent = 0.0
    for count in counts.values():
        p = count / length
        ent -= p * math.log2(p)
    return ent


def _char_class_count(value: str) -> int:
    classes = 0
    if any("a" <= c <= "z" for c in value):
        classes += 1
    if any("A" <= c <= "Z" for c in value):
        classes += 1
    if any("0" <= c <= "9" for c in value):
        classes += 1
    if any(not c.isalnum() for c in value):
        classes += 1
    return classes


def _is_private_ipv4(ip_str: str) -> bool:
    parts = ip_str.split(".")
    if len(parts) != 4:
        return False
    try:
        octets = [int(p) for p in parts]
    except ValueError:
        return False
    if any(o < 0 or o > 255 for o in octets):
        return False
    a, b, _, _ = octets
    # RFC 1918 private LAN + RFC 6598 CGNAT/Tailscale (explicitly excluding 127.0.0.0/8 loopback & 0.0.0.0).
    if a == 10:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    if a == 192 and b == 168:
        return True
    if a == 100 and 64 <= b <= 127:
        return True
    return False


# ---------------------------------------------------------------------------
# L1 Compiled Regular Expressions
# ---------------------------------------------------------------------------

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|PGP PRIVATE KEY BLOCK|OPENSSH PRIVATE KEY|"
    r"RSA PRIVATE KEY|EC PRIVATE KEY|DSA PRIVATE KEY|CERTIFICATE)-----"
    r"[\s\S]*?(?:-----END [A-Z0-9 ]*(?:PRIVATE KEY|PGP PRIVATE KEY BLOCK|OPENSSH PRIVATE KEY|"
    r"RSA PRIVATE KEY|EC PRIVATE KEY|DSA PRIVATE KEY|CERTIFICATE)-----|(?=\n\n|\Z))",
    re.IGNORECASE,
)

# High-precision Gitleaks + vault._DLP_RULES + PRIVATE_MATERIAL token signatures.
_DIRECT_SECRET_RULES: tuple[tuple[str, str, re.Pattern[str], int], ...] = (
    # (rule_name, entity_type, pattern, priority_rank [lower = higher priority])
    ("pem_private_key", "SECRET", _PEM_BLOCK_RE, 1),
    (
        "db_connection_string",
        "SECRET",
        re.compile(
            r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|amqps|mssql|sqlserver)"
            r"://[^\s\"'`<>()\[\]{}]+"
        ),
        2,
    ),
    (
        "slack_webhook",
        "SECRET",
        re.compile(r"https://hooks\.slack\.com/services/T[A-Z0-9]{8,}/B[A-Z0-9]{8,}/[A-Za-z0-9]{16,}"),
        2,
    ),
    (
        "github_token",
        "SECRET",
        re.compile(r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        3,
    ),
    (
        "slack_token",
        "SECRET",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
        3,
    ),
    (
        "aws_access_key",
        "SECRET",
        re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b"),
        3,
    ),
    (
        "google_api_key",
        "SECRET",
        re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"),
        3,
    ),
    (
        "anthropic_api_key",
        "SECRET",
        re.compile(r"\bsk-ant-(?:api\d{2}-)?[A-Za-z0-9_-]{16,}\b"),
        3,
    ),
    (
        "stripe_key",
        "SECRET",
        re.compile(r"\b(?:(?:sk|pk|rk)_(?:live|test)_[0-9A-Za-z]{16,}|whsec_[0-9A-Za-z]{16,})\b"),
        3,
    ),
    (
        "openai_or_sk_key",
        "SECRET",
        re.compile(r"\bsk-(?:proj-|svcacct-|admin-|live-|test-)?[A-Za-z0-9_.-]{12,}\b"),
        4,
    ),
    (
        "service_api_token",
        "SECRET",
        re.compile(
            r"\b(?:tskey-(?:auth-|api-|client-)?[A-Za-z0-9_-]{12,}"
            r"|avk_[A-Za-z0-9_-]{16,}"
            r"|hf_[A-Za-z0-9]{20,}"
            r"|npm_[A-Za-z0-9]{20,}"
            r"|pypi-[A-Za-z0-9_-]{20,}"
            r"|glpat-[A-Za-z0-9_-]{16,})\b"
        ),
        4,
    ),
    (
        "jwt_token",
        "SECRET",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        4,
    ),
)

_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._~+/=-]{8,})")

# Key-value credentials (integrating PRIVATE_MATERIAL + vault._DLP_RULES).
# Group 1 = double-quoted value, Group 2 = single-quoted value, Group 3 = unquoted value.
_KV_SECRET_RE = re.compile(
    r"""(?i)(?:\b(?:app_?secret|access_?token|refresh_?token|api_?key|auth_?key|secret_?key"""
    r"""|private_?key|client_?secret|session_?token|relay_?session|x-api-key|authorization"""
    r"""|passwd|password|csrf_?token|xsrf_?token|x-csrf-token|x-xsrf-token|csrftoken"""
    r"""|nativeThreadId|codexThreadId)\b)["'\s]*[:=]\s*"""
    r"""(?:"((?:[^"\\\r\n]|\\.)+)"|'((?:[^'\\\r\n]|\\.)+)'|([^\s"'`,;<>()\[\]{}][^\s`,;<>()\[\]{}]{5,}))"""
)

# Context-gated Shannon entropy candidate detector (EN & ZH keywords).
_ENTROPY_CONTEXT_RE = re.compile(
    r"""(?i)(?:(?:secret|token|api[_-]?key|password|passwd|pwd|credential|private[_-]?key|auth[_-]?key"""
    r"""|signing[_-]?key|encryption[_-]?key|webhook[_-]?secret|client[_-]?secret|access[_-]?key"""
    r"""|密钥|密码|口令|令牌|私钥|凭据)[A-Za-z0-9_-]{0,16})"""
    r"""\s*(?:[:=]|is|为|是)\s*"""
    r"""(?:"([A-Za-z0-9+/=_\-!@#$%^&*.~]{16,128})"|'([A-Za-z0-9+/=_\-!@#$%^&*.~]{16,128})'|([A-Za-z0-9+/=_\-!@#$%^&*.~]{16,128}))"""
)

_HOST_PATH_RE = re.compile(
    r"""(?:[A-Za-z]:\\(?:Users|Windows|Program Files|ProgramData|AppData|Documents and Settings)\\[^\s"'`<>|]+"""
    r"""|[A-Za-z]:/(?:Users|Windows|Program Files|ProgramData|AppData|home|root)/[^\s"'`<>|]*"""
    r"""|(?<![A-Za-z0-9:])(?:/home/|/root/|/Users/|/media/|/etc/(?:passwd|shadow|ssh)|/var/lib/avalon)[^\s"'`<>|]*)"""
)

_IPV4_RE = re.compile(r"(?<![0-9.])((?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3})(?![0-9.])")

# Internal hostnames (*.local, *.internal, *.corp, *.intranet, *.lan):
# Require >=2 labels before internal TLD, OR a hyphenated hostname, OR URL/email prefix (:// or @)
# to avoid false positives on code attributes like `threading.local` or an internal attribute.
_INTERNAL_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"("
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.){2,}(?:local|internal|corp|intranet|lan)"
    r"|[A-Za-z0-9]+-[A-Za-z0-9-]*\.(?:local|internal|corp|intranet|lan)"
    r"|(?<=://)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.(?:local|internal|corp|intranet|lan)"
    r"|(?<=@)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.(?:local|internal|corp|intranet|lan)"
    r")"
    r"(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)

# Structured PII regexes.
_CN_ID_RE = re.compile(
    r"(?<![0-9A-Za-z_])([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx])(?![0-9A-Za-z_])"
)

_CN_MOBILE_RE = re.compile(
    r"(?<![0-9A-Za-z_])((?:\+?86[-\s]?)?1(?:3\d|4[014-9]|5[0-35-9]|6[2567]|7[0-8]|8\d|9[0-35-9])(?:[-\s]?\d{4}){2})(?![0-9A-Za-z_])"
)

_BANK_CARD_RE = re.compile(
    r"(?<![0-9A-Za-z_])(\d(?:[ -]?\d){12,18})(?![0-9A-Za-z_])"
)

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"([A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.[A-Za-z]{2,24})"
    r"(?![A-Za-z0-9._%+-])"
)

_TRAILING_PATH_PUNCT = ",;)}]。，！？：；"


def _trim_host_path_end(text: str, start: int, end: int) -> int:
    while end > start and text[end - 1] in _TRAILING_PATH_PUNCT:
        ch = text[end - 1]
        sub = text[start:end]
        if ch == ")" and sub.count("(") >= sub.count(")"):
            break
        if ch == "}" and sub.count("{") >= sub.count("}"):
            break
        end -= 1
    return end


# ---------------------------------------------------------------------------
# Timeout Helper (bounded ThreadPoolExecutor to prevent unbounded thread growth)
# ---------------------------------------------------------------------------

_L2_MAX_WORKERS = 2
_L2_MAX_INFLIGHT = 8
_L2_EXECUTOR_LOCK = threading.Lock()
_L2_EXECUTOR: ThreadPoolExecutor | None = None
_L2_INFLIGHT_SEM = threading.BoundedSemaphore(_L2_MAX_INFLIGHT)


def _shutdown_l2_executor() -> None:
    global _L2_EXECUTOR
    with _L2_EXECUTOR_LOCK:
        ex = _L2_EXECUTOR
        _L2_EXECUTOR = None
    if ex is not None:
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


atexit.register(_shutdown_l2_executor)


def _get_l2_executor() -> ThreadPoolExecutor:
    global _L2_EXECUTOR
    with _L2_EXECUTOR_LOCK:
        if _L2_EXECUTOR is None:
            _L2_EXECUTOR = ThreadPoolExecutor(
                max_workers=_L2_MAX_WORKERS,
                thread_name_prefix="privacy-l2",
            )
        return _L2_EXECUTOR


def _run_with_timeout(fn, timeout_s: float):
    eff_timeout = max(0.01, float(timeout_s))
    if not _L2_INFLIGHT_SEM.acquire(blocking=False):
        raise TimeoutError(f"L2 PII backend saturated (max {_L2_MAX_INFLIGHT} inflight)")
    try:
        fut = _get_l2_executor().submit(fn)
    except BaseException:
        _L2_INFLIGHT_SEM.release()
        raise
    fut.add_done_callback(lambda _f: _L2_INFLIGHT_SEM.release())
    try:
        return fut.result(timeout=eff_timeout)
    except FuturesTimeoutError:
        fut.cancel()
        raise TimeoutError(f"L2 PII backend timed out after {timeout_s:.2f}s") from None


# ---------------------------------------------------------------------------
# Seed Persistence & Category Normalization
# ---------------------------------------------------------------------------

def _read_seed_file_no_symlink(path: Path) -> str | None:
    if path.is_symlink():
        raise ValueError(f"refused to use symlink for privacy seed path: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (getattr(errno, "ELOOP", -1), getattr(errno, "EMLINK", -1)):
            raise ValueError(f"refused to use symlink for privacy seed path: {path}") from exc
        if path.is_dir():
            raise ValueError(f"privacy seed path must be a regular file, not a directory: {path}") from exc
        raise
    try:
        handle = os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        return handle.read().strip()


def _retry_read_winning_seed(path: Path) -> bytes | None:
    for attempt in range(6):
        raw = _read_seed_file_no_symlink(path)
        if raw is not None and len(raw) >= 32:
            return raw.encode("utf-8")
        if attempt < 5:
            time.sleep(0.01)
    return None


def load_or_create_seed(seed_path: str | Path) -> bytes:
    """Load or atomically create a persistent 32-byte local HMAC seed (0600, symlink-safe, create-once)."""
    path = Path(seed_path)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError(f"refused to use symlink for privacy seed path: {path}")
    if path.exists() and path.is_dir():
        raise ValueError(f"privacy seed path must be a regular file, not a directory: {path}")

    existing = _read_seed_file_no_symlink(path)
    if existing is not None and len(existing) >= 32:
        return existing.encode("utf-8")

    ensure_private_dir(path.parent, parents=True, exist_ok=True)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError(f"refused to use symlink for privacy seed path: {path}")
    generated = secrets.token_hex(32)
    payload = (generated + "\n").encode("utf-8")

    # Stage complete 0600 seed in a private temp file, then atomically publish with create-once `os.link`.
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        ensure_private_file_permissions(tmp_path, 0o600)
        if path.is_symlink():
            raise ValueError(f"refused to use symlink for privacy seed path: {path}")
        try:
            os.link(os.fspath(tmp_path), os.fspath(path))
            return generated.encode("utf-8")
        except FileExistsError:
            winning = _retry_read_winning_seed(path)
            if winning is not None:
                return winning
            if path.is_symlink():
                raise ValueError(f"refused to use symlink for privacy seed path: {path}")
            # Existing file was empty/corrupt (not created concurrently with valid seed): replace atomically.
            atomic_write_text(path, generated + "\n", mode=0o600, create_parents=True)
            return generated.encode("utf-8")
        except OSError:
            # Filesystems without hard-link support: fall back to atomic O_CREAT | O_EXCL create-once.
            create_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                cfd = os.open(os.fspath(path), create_flags, 0o600)
            except FileExistsError:
                winning = _retry_read_winning_seed(path)
                if winning is not None:
                    return winning
                if path.is_symlink():
                    raise ValueError(f"refused to use symlink for privacy seed path: {path}")
                atomic_write_text(path, generated + "\n", mode=0o600, create_parents=True)
                return generated.encode("utf-8")
            with os.fdopen(cfd, "wb") as ch:
                ch.write(payload)
                ch.flush()
                try:
                    os.fsync(ch.fileno())
                except OSError:
                    pass
            ensure_private_file_permissions(path, 0o600)
            return generated.encode("utf-8")
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def normalize_categories(raw: Any) -> dict[str, bool]:
    """Normalize category toggles from dict[str, bool] or list[str] into canonical bool map."""
    out = dict(DEFAULT_CATEGORIES)
    if raw is None:
        return out
    if isinstance(raw, (list, tuple, set)):
        out = {k: False for k in DEFAULT_CATEGORIES}
        for item in raw:
            if isinstance(item, str):
                key = _CATEGORY_ALIASES.get(item.strip().lower(), item.strip().lower())
                if key in out:
                    out[key] = True
        return out
    if isinstance(raw, dict):
        explicit_keys: set[str] = set()
        for k, v in raw.items():
            if not isinstance(k, str):
                continue
            key = _CATEGORY_ALIASES.get(k.strip().lower(), k.strip().lower())
            if key in out:
                out[key] = bool(v)
                explicit_keys.add(key)
        if "secrets" in explicit_keys and "paths" not in explicit_keys:
            out["paths"] = out["secrets"]
        return out
    raise ValueError("privacy categories must be a mapping or list of category names")


# ---------------------------------------------------------------------------
# Thread-Safe SHA-256 LRU Span Cache
# ---------------------------------------------------------------------------

class _SpanLRUCache:
    """Bounded thread-safe LRU cache keyed by `(sha256(text), config_sig)` storing offsets only."""

    def __init__(self, max_entries: int = 2048):
        self._max = max(0, int(max_entries))
        self._lock = threading.Lock()
        self._data: OrderedDict[tuple[str, str], tuple[_CachedSpanMeta, ...]] = OrderedDict()

    def get(self, key: tuple[str, str]) -> tuple[_CachedSpanMeta, ...] | None:
        if self._max <= 0:
            return None
        with self._lock:
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
            return val

    def put(self, key: tuple[str, str], spans: tuple[_CachedSpanMeta, ...]) -> None:
        if self._max <= 0:
            return
        with self._lock:
            self._data[key] = spans
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


# ---------------------------------------------------------------------------
# Core PrivacyEngine
# ---------------------------------------------------------------------------

class PrivacyEngine:
    """Modular L1 + optional L2 privacy detection and protocol-safe masking engine."""

    MAX_REQUEST_VAULT = 2048

    def __init__(
        self,
        *,
        mode: str = "mask",
        hmac_seed: str | bytes | None = None,
        seed_path: str | Path | None = None,
        state_dir: str | Path | None = None,
        categories: dict[str, bool] | list[str] | None = None,
        allowlist: list[str] | tuple[str, ...] | set[str] | None = None,
        denylist: list[str] | tuple[str, ...] | set[str] | None = None,
        custom_labels: list[str] | tuple[str, ...] | None = None,
        l2_backend: PiiDetectorBackend | None = None,
        fail_mode: str = "open",
        l2_timeout_s: float = 2.0,
        cache_max_entries: int = 2048,
    ):
        if mode not in {"off", "block", "redact", "mask"}:
            raise ValueError("privacy mode must be 'off', 'block', 'redact', or 'mask'")
        if fail_mode not in {"open", "closed"}:
            raise ValueError("privacy fail_mode must be 'open' or 'closed'")
        if not isinstance(l2_timeout_s, (int, float)) or isinstance(l2_timeout_s, bool) or l2_timeout_s <= 0:
            raise ValueError("privacy l2_timeout_s must be a positive number")
        if type(cache_max_entries) is not int or cache_max_entries < 0:
            raise ValueError("privacy cache_max_entries must be a non-negative integer")

        self.mode = mode
        self.categories = normalize_categories(categories)
        self.fail_mode = fail_mode
        self.l2_timeout_s = float(l2_timeout_s)
        self.l2_backend = l2_backend

        if hmac_seed is not None:
            if isinstance(hmac_seed, bytes):
                self._seed = hmac_seed
            elif isinstance(hmac_seed, str):
                self._seed = hmac_seed.encode("utf-8") if hmac_seed else secrets.token_bytes(32)
            else:
                raise ValueError("privacy hmac_seed must be a string or bytes")
            self._seed_source = "explicit"
        elif seed_path is not None:
            self._seed = load_or_create_seed(seed_path)
            self._seed_source = "file"
        elif state_dir is not None:
            default_seed = Path(state_dir) / "model-profiles" / "privacy-seed.key"
            self._seed = load_or_create_seed(default_seed)
            self._seed_source = "state_file"
        else:
            # Process-stable random seed keeps multi-turn Prompt Cache stable without disk state.
            self._seed = secrets.token_bytes(32)
            self._seed_source = "ephemeral_process"

        self.allowlist = self._clean_term_list(allowlist, "allowlist")
        self._allowlist_exact = frozenset(self.allowlist)
        self._allowlist_lower = frozenset(t.lower() for t in self.allowlist)

        self.denylist = sorted(
            self._clean_term_list(denylist, "denylist"),
            key=len,
            reverse=True,
        )
        self._denylist_patterns = self._compile_denylist(self.denylist)

        self.custom_labels = self._clean_term_list(custom_labels, "custom_labels")

        self._cache = _SpanLRUCache(max_entries=cache_max_entries)
        self._config_sig = self._compute_config_signature()

        self._lock = threading.Lock()
        self._total_scans = 0
        self._total_hits = 0
        self._hits_by_type: dict[str, int] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._l1_calls = 0
        self._l1_latency_ms = 0.0
        self._l2_calls = 0
        self._l2_latency_ms = 0.0
        self._l2_fallbacks = 0
        self._l2_errors = 0
        self._l2_last_error = ""

    @staticmethod
    def _clean_term_list(raw: Any, field_name: str) -> list[str]:
        if raw is None:
            return []
        if not isinstance(raw, (list, tuple, set)):
            raise ValueError(f"privacy {field_name} must be a list of strings")
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, str):
                raise ValueError(f"privacy {field_name} entries must be strings")
            term = item.strip()
            if term and term not in seen:
                seen.add(term)
                cleaned.append(term)
        return cleaned

    @staticmethod
    def _compile_denylist(terms: list[str]) -> list[tuple[str, re.Pattern[str]]]:
        compiled: list[tuple[str, re.Pattern[str]]] = []
        for term in terms:
            escaped = re.escape(term)
            is_ascii_word = all(ord(c) < 128 and (c.isalnum() or c == "_") for c in term)
            if is_ascii_word:
                pat = re.compile(rf"(?i)(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])")
            else:
                pat = re.compile(escaped, re.IGNORECASE)
            compiled.append((term, pat))
        return compiled

    def _compute_config_signature(self) -> str:
        l2_sig = ""
        if self.l2_backend is not None:
            try:
                l2_sig = json.dumps(self.l2_backend.info(), sort_keys=True, ensure_ascii=False)
            except Exception:
                l2_sig = type(self.l2_backend).__name__
        payload = json.dumps(
            {
                "v": RULES_VERSION,
                "cat": self.categories,
                "al": sorted(self.allowlist),
                "dl": self.denylist,
                "cl": self.custom_labels,
                "l2": l2_sig,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def _is_allowlisted(self, text: str) -> bool:
        if not self._allowlist_exact:
            return False
        stripped = text.strip()
        return stripped in self._allowlist_exact or stripped.lower() in self._allowlist_lower

    def make_placeholder(
        self,
        entity_type: str,
        original_text: str,
        *,
        session_scope: str = "default",
    ) -> str:
        """Deterministically derive semantic placeholder `{{<ENTITY>_<8hex>}}` for Prompt Cache stability."""
        tag = normalize_entity_type(entity_type)
        scope = str(session_scope or "default")
        msg = f"{scope}\x00{tag}\x00{original_text}".encode("utf-8")
        digest = hmac.new(self._seed, msg, hashlib.sha256).hexdigest()[:8]
        return f"{{{{{tag}_{digest}}}}}"

    # -----------------------------------------------------------------------
    # L1 Detection
    # -----------------------------------------------------------------------

    def detect_l1(self, text: str) -> list[PiiSpan]:
        """Run all enabled L1 deterministic rules + custom denylist on `text`."""
        if not isinstance(text, str) or not text:
            return []

        candidates: list[tuple[int, PiiSpan]] = []
        cats = self.categories

        # 1. Direct secrets & credentials (Gitleaks + PRIVATE_MATERIAL + vault._DLP_RULES)
        if cats.get("secrets", True):
            for rule_name, entity_type, pattern, prio in _DIRECT_SECRET_RULES:
                for m in pattern.finditer(text):
                    val = m.group(0)
                    if PLACEHOLDER_RE.fullmatch(val):
                        continue
                    candidates.append((
                        prio,
                        PiiSpan(m.start(), m.end(), entity_type, rule_name, val, 1.0, "l1"),
                    ))

            for m in _BEARER_TOKEN_RE.finditer(text):
                val = m.group(1)
                if PLACEHOLDER_RE.fullmatch(val) or val.lower() in _NON_SECRET_LITERAL_VALUES:
                    continue
                candidates.append((
                    5,
                    PiiSpan(m.start(1), m.end(1), "SECRET", "bearer_token", val, 1.0, "l1"),
                ))

            for m in _KV_SECRET_RE.finditer(text):
                grp = 1 if m.group(1) is not None else (2 if m.group(2) is not None else 3)
                val = m.group(grp)
                if not val or len(val) < 6:
                    continue
                if PLACEHOLDER_RE.fullmatch(val) or val.strip().lower() in _NON_SECRET_LITERAL_VALUES:
                    continue
                candidates.append((
                    6,
                    PiiSpan(m.start(grp), m.end(grp), "SECRET", "kv_secret", val, 1.0, "l1"),
                ))

            # Context-gated Shannon entropy detector for unknown high-entropy secrets.
            for m in _ENTROPY_CONTEXT_RE.finditer(text):
                grp = 1 if m.group(1) is not None else (2 if m.group(2) is not None else 3)
                val = m.group(grp)
                if not val or PLACEHOLDER_RE.fullmatch(val):
                    continue
                low = val.lower()
                if low in _NON_SECRET_LITERAL_VALUES or low.startswith(("http://", "https://", "/")):
                    continue
                ent = shannon_entropy(val)
                classes = _char_class_count(val)
                if (ent >= 3.5 and classes >= 3) or (len(val) >= 20 and ent >= 3.8 and classes >= 2):
                    candidates.append((
                        15,
                        PiiSpan(m.start(grp), m.end(grp), "SECRET", "high_entropy_secret", val, 0.9, "l1"),
                    ))

        # 2. Host absolute paths
        if cats.get("paths", True):
            for m in _HOST_PATH_RE.finditer(text):
                s = m.start()
                e = _trim_host_path_end(text, s, m.end())
                val = text[s:e]
                if len(val) >= 5 and not PLACEHOLDER_RE.fullmatch(val):
                    candidates.append((
                        7,
                        PiiSpan(s, e, "SECRET", "host_absolute_path", val, 1.0, "l1"),
                    ))

        # 3. Private IPs & internal hostnames
        if cats.get("network", True):
            for m in _IPV4_RE.finditer(text):
                val = m.group(1)
                if _is_private_ipv4(val):
                    candidates.append((
                        8,
                        PiiSpan(m.start(1), m.end(1), "SECRET", "private_ip", val, 1.0, "l1"),
                    ))
            for m in _INTERNAL_DOMAIN_RE.finditer(text):
                val = m.group(1)
                if val.lower().endswith(".localhost"):
                    continue
                candidates.append((
                    8,
                    PiiSpan(m.start(1), m.end(1), "SECRET", "internal_domain", val, 1.0, "l1"),
                ))

        # 4. Chinese 18-digit national ID (ISO 7064 MOD 11-2)
        if cats.get("id_card", True):
            for m in _CN_ID_RE.finditer(text):
                val = m.group(1)
                if is_valid_cn_id(val):
                    candidates.append((
                        4,
                        PiiSpan(m.start(1), m.end(1), "PII_ID", "cn_id_18", val, 1.0, "l1"),
                    ))

        # 5. Bank / Credit card (IIN + Luhn)
        if cats.get("bank_card", True):
            for m in _BANK_CARD_RE.finditer(text):
                val = m.group(1)
                if is_valid_bank_card(val):
                    candidates.append((
                        5,
                        PiiSpan(m.start(1), m.end(1), "PII_CARD", "bank_card_luhn", val, 1.0, "l1"),
                    ))

        # 6. Chinese 11-digit mobile phone
        if cats.get("phone", True):
            for m in _CN_MOBILE_RE.finditer(text):
                val = m.group(1)
                digits = re.sub(r"\D", "", val)
                if len(digits) == 11 or (len(digits) == 13 and digits.startswith("86")):
                    candidates.append((
                        6,
                        PiiSpan(m.start(1), m.end(1), "PII_PHONE", "cn_mobile", val, 1.0, "l1"),
                    ))

        # 7. Email addresses
        if cats.get("email", True):
            for m in _EMAIL_RE.finditer(text):
                val = m.group(1)
                candidates.append((
                    7,
                    PiiSpan(m.start(1), m.end(1), "PII_EMAIL", "email", val, 1.0, "l1"),
                ))

        # 8. Custom denylist (internal codenames / company names -> PII_CUSTOM)
        if cats.get("custom", True) and self._denylist_patterns:
            for _term, pat in self._denylist_patterns:
                for m in pat.finditer(text):
                    val = m.group(0)
                    candidates.append((
                        3,
                        PiiSpan(m.start(), m.end(), "PII_CUSTOM", "custom_denylist", val, 1.0, "custom"),
                    ))

        return self._merge_candidates(text, candidates)

    def _category_enabled_for_entity(self, entity_type: str) -> bool:
        tag = normalize_entity_type(entity_type)
        cat_map = {
            "SECRET": "secrets",
            "PII_PHONE": "phone",
            "PII_ID": "id_card",
            "PII_CARD": "bank_card",
            "PII_EMAIL": "email",
            "PII_PERSON": "person",
            "PII_ADDRESS": "address",
            "PII_CUSTOM": "custom",
        }
        cat = cat_map.get(tag, "custom")
        return bool(self.categories.get(cat, True))

    def _merge_candidates(self, text: str, candidates: list[tuple[int, PiiSpan]]) -> list[PiiSpan]:
        if not candidates:
            return []
        placeholder_ranges = (
            [(m.start(), m.end()) for m in PLACEHOLDER_RE.finditer(text)]
            if "{{" in text
            else []
        )
        filtered: list[tuple[int, PiiSpan]] = []
        n = len(text)
        for prio, sp in candidates:
            if sp.start < 0 or sp.end <= sp.start or sp.end > n:
                continue
            if placeholder_ranges and any(not (sp.end <= ps or sp.start >= pe) for ps, pe in placeholder_ranges):
                continue
            val = text[sp.start:sp.end]
            if not val or PLACEHOLDER_RE.fullmatch(val):
                continue
            if self._is_allowlisted(val):
                continue
            if sp.text != val:
                sp = PiiSpan(sp.start, sp.end, sp.entity_type, sp.rule, val, sp.confidence, sp.source)
            filtered.append((prio, sp))

        # Sort by priority rank ascending, span length descending, confidence descending, start ascending.
        filtered.sort(key=lambda item: (item[0], -(item[1].end - item[1].start), -item[1].confidence, item[1].start))

        selected: list[PiiSpan] = []
        for _prio, sp in filtered:
            overlaps = any(not (sp.end <= existing.start or sp.start >= existing.end) for existing in selected)
            if not overlaps:
                selected.append(sp)
        selected.sort(key=lambda sp: sp.start)
        return selected

    # -----------------------------------------------------------------------
    # Combined L1 + L2 Detection with SHA-256 Incremental LRU Cache
    # -----------------------------------------------------------------------

    def detect_text(self, text: str) -> list[PiiSpan]:
        """Detect sensitive spans in `text` using SHA-256 LRU cache + L1 + optional L2 backend."""
        if not isinstance(text, str) or not text:
            return []

        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        cache_key = (digest, self._config_sig)
        cached = self._cache.get(cache_key)
        if cached is not None:
            with self._lock:
                self._cache_hits += 1
            return [
                PiiSpan(
                    start=m.start,
                    end=m.end,
                    entity_type=m.entity_type,
                    rule=m.rule,
                    text=text[m.start:m.end],
                    confidence=m.confidence,
                    source=m.source,
                )
                for m in cached
                if 0 <= m.start < m.end <= len(text)
            ]

        with self._lock:
            self._cache_misses += 1

        t0 = time.monotonic()
        l1_spans = self.detect_l1(text)
        l1_ms = (time.monotonic() - t0) * 1000.0
        with self._lock:
            self._l1_calls += 1
            self._l1_latency_ms += l1_ms

        merged_candidates: list[tuple[int, PiiSpan]] = [(5, sp) for sp in l1_spans]
        l2_failed = False

        if self.l2_backend is not None:
            t_l2 = time.monotonic()
            try:
                labels = list(self.custom_labels) if self.custom_labels else None
                raw_l2 = _run_with_timeout(
                    lambda: self.l2_backend.detect(text, custom_labels=labels),
                    self.l2_timeout_s,
                )
                l2_ms = (time.monotonic() - t_l2) * 1000.0
                with self._lock:
                    self._l2_calls += 1
                    self._l2_latency_ms += l2_ms
                for sp in raw_l2 or []:
                    if not isinstance(sp, PiiSpan):
                        continue
                    norm_type = normalize_entity_type(sp.entity_type)
                    if not self._category_enabled_for_entity(norm_type):
                        continue
                    normalized = PiiSpan(
                        start=sp.start,
                        end=sp.end,
                        entity_type=norm_type,
                        rule=sp.rule or "l2_ner",
                        text=text[sp.start:sp.end] if 0 <= sp.start < sp.end <= len(text) else sp.text,
                        confidence=float(sp.confidence),
                        source=sp.source or "l2",
                    )
                    merged_candidates.append((10, normalized))
            except Exception as exc:
                l2_failed = True
                err_name = f"{type(exc).__name__}: {str(exc)[:120]}"
                with self._lock:
                    self._l2_calls += 1
                    self._l2_errors += 1
                    self._l2_last_error = err_name
                    if self.fail_mode == "open":
                        self._l2_fallbacks += 1
                if self.fail_mode == "closed":
                    raise PrivacyBackendError(f"L2 privacy detector failed ({err_name})") from exc

        final_spans = self._merge_candidates(text, merged_candidates)

        # Do NOT poison the cache with degraded L1-only results if L2 transiently failed in fail-open mode.
        if not l2_failed:
            meta = tuple(
                _CachedSpanMeta(
                    start=sp.start,
                    end=sp.end,
                    entity_type=sp.entity_type,
                    rule=sp.rule,
                    confidence=sp.confidence,
                    source=sp.source,
                )
                for sp in final_spans
            )
            self._cache.put(cache_key, meta)

        return final_spans

    # -----------------------------------------------------------------------
    # String & Protocol-Safe Payload Transformation
    # -----------------------------------------------------------------------

    def transform_text(
        self,
        text: str,
        *,
        mode: str | None = None,
        session_scope: str = "default",
        mask_map: dict[str, str] | None = None,
        reverse_map: dict[str, str] | None = None,
        redacted_values: set[str] | None = None,
        count_metrics: bool = True,
    ) -> tuple[str, list[PiiSpan]]:
        """Detect and apply `block` / `redact` / `mask` to a single content string."""
        eff_mode = self.mode if mode is None else mode
        if eff_mode == "off" or not isinstance(text, str) or not text:
            return text, []

        spans = self.detect_text(text)
        if not spans:
            return text, []

        if eff_mode == "block":
            if count_metrics:
                with self._lock:
                    self._total_hits += len(spans)
                    for sp in spans:
                        self._hits_by_type[sp.entity_type] = self._hits_by_type.get(sp.entity_type, 0) + 1
            raise PrivacyBlockedError(
                "privacy_guard blocked request containing sensitive material",
                spans=spans,
            )

        out_parts: list[str] = []
        cursor = 0
        for sp in spans:
            if sp.start > cursor:
                out_parts.append(text[cursor:sp.start])
            secret_val = text[sp.start:sp.end]
            if eff_mode == "redact":
                out_parts.append(f"[REDACTED:{sp.entity_type}]" if sp.entity_type != "SECRET" else "[REDACTED]")
                if redacted_values is not None:
                    redacted_values.add(secret_val)
            else:
                token = self.make_placeholder(sp.entity_type, secret_val, session_scope=session_scope)
                out_parts.append(token)
                if mask_map is not None:
                    if token in mask_map or len(mask_map) < self.MAX_REQUEST_VAULT:
                        mask_map[token] = secret_val
                if reverse_map is not None:
                    if secret_val in reverse_map or len(reverse_map) < self.MAX_REQUEST_VAULT:
                        reverse_map[secret_val] = token
            if count_metrics:
                with self._lock:
                    self._total_hits += 1
                    self._hits_by_type[sp.entity_type] = self._hits_by_type.get(sp.entity_type, 0) + 1
            cursor = sp.end
        if cursor < len(text):
            out_parts.append(text[cursor:])
        return "".join(out_parts), spans

    def _scan_json_value(self, value: Any, *, transform_fn) -> Any:
        """Recursively scan arbitrary JSON tool argument/result values while skipping protocol keys."""
        if isinstance(value, str):
            return transform_fn(value)
        if isinstance(value, list):
            return [self._scan_json_value(item, transform_fn=transform_fn) for item in value]
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                if isinstance(k, str) and k in SKIP_PROTOCOL_KEYS:
                    out[k] = v
                else:
                    out[k] = self._scan_json_value(v, transform_fn=transform_fn)
            return out
        return value

    def _scan_json_encoded_arguments(self, raw_args: Any, *, transform_fn) -> Any:
        """Scan a JSON-encoded `arguments` string by parsing first so escaped chars match raw secrets."""
        if not isinstance(raw_args, str) or not raw_args:
            return raw_args
        try:
            parsed = json.loads(raw_args)
        except ValueError:
            return transform_fn(raw_args)
        transformed = self._scan_json_value(parsed, transform_fn=transform_fn)
        if transformed == parsed:
            return raw_args
        return json.dumps(transformed, ensure_ascii=False)

    def _scan_content_blocks(self, content: Any, *, transform_fn) -> Any:
        """Scan string or multimodal/Anthropic/Responses content block lists safely."""
        if isinstance(content, str):
            return transform_fn(content)
        if not isinstance(content, list):
            return content
        out = []
        for block in content:
            if isinstance(block, str):
                out.append(transform_fn(block))
                continue
            if not isinstance(block, dict):
                out.append(block)
                continue
            b = dict(block)
            btype = b.get("type")
            if btype in {"text", "input_text", "output_text", "summary_text"} or (btype is None and "text" in b):
                if isinstance(b.get("text"), str):
                    b["text"] = transform_fn(b["text"])
            elif btype == "thinking":
                if isinstance(b.get("thinking"), str):
                    b["thinking"] = transform_fn(b["thinking"])
            elif btype == "tool_result":
                # Strictly skip tool_use_id / type / is_error; scan only content.
                if "content" in b:
                    b["content"] = self._scan_content_blocks(b["content"], transform_fn=transform_fn)
            elif btype == "tool_use":
                # Strictly skip id / name / type; scan only input values.
                if "input" in b:
                    b["input"] = self._scan_json_value(b["input"], transform_fn=transform_fn)
            elif "text" in b and isinstance(b["text"], str):
                b["text"] = transform_fn(b["text"])
            out.append(b)
        return out

    def _scan_message(self, msg: Any, *, transform_fn) -> Any:
        if not isinstance(msg, dict):
            return msg
        out = dict(msg)
        if "content" in out and out["content"] is not None:
            out["content"] = self._scan_content_blocks(out["content"], transform_fn=transform_fn)
        for thought_key in ("reasoning_content", "reasoning"):
            if isinstance(out.get(thought_key), str):
                out[thought_key] = transform_fn(out[thought_key])
        if isinstance(out.get("tool_calls"), list):
            new_calls = []
            for tc in out["tool_calls"]:
                if not isinstance(tc, dict):
                    new_calls.append(tc)
                    continue
                tc_copy = dict(tc)
                fn = tc_copy.get("function")
                if isinstance(fn, dict) and "arguments" in fn:
                    fn_copy = dict(fn)
                    fn_copy["arguments"] = self._scan_json_encoded_arguments(fn["arguments"], transform_fn=transform_fn)
                    tc_copy["function"] = fn_copy
                new_calls.append(tc_copy)
            out["tool_calls"] = new_calls
        return out

    def _scan_responses_input(self, inp: Any, *, transform_fn) -> Any:
        if isinstance(inp, str):
            return transform_fn(inp)
        if not isinstance(inp, list):
            return inp
        out = []
        for item in inp:
            if isinstance(item, str):
                out.append(transform_fn(item))
                continue
            if not isinstance(item, dict):
                out.append(item)
                continue
            it = dict(item)
            itype = it.get("type")
            if itype == "function_call_output":
                # Strictly skip call_id / id / type; scan only output.
                if isinstance(it.get("output"), str):
                    it["output"] = self._scan_json_encoded_arguments(it["output"], transform_fn=transform_fn)
                elif it.get("output") is not None:
                    it["output"] = self._scan_json_value(it["output"], transform_fn=transform_fn)
            elif itype == "function_call":
                # Strictly skip call_id / id / name / type; scan only arguments.
                if isinstance(it.get("arguments"), str):
                    it["arguments"] = self._scan_json_encoded_arguments(it["arguments"], transform_fn=transform_fn)
                elif it.get("arguments") is not None:
                    it["arguments"] = self._scan_json_value(it["arguments"], transform_fn=transform_fn)
            elif itype == "reasoning":
                if isinstance(it.get("summary"), list):
                    it["summary"] = self._scan_content_blocks(it["summary"], transform_fn=transform_fn)
            else:
                if "content" in it and it["content"] is not None:
                    it["content"] = self._scan_content_blocks(it["content"], transform_fn=transform_fn)
            out.append(it)
        return out

    def _scan_gemini_contents(self, contents: Any, *, transform_fn) -> Any:
        if not isinstance(contents, list):
            return contents
        out = []
        for entry in contents:
            if not isinstance(entry, dict):
                out.append(entry)
                continue
            ent = dict(entry)
            parts = ent.get("parts")
            if isinstance(parts, list):
                new_parts = []
                for p in parts:
                    if not isinstance(p, dict):
                        new_parts.append(p)
                        continue
                    pc = dict(p)
                    if isinstance(pc.get("text"), str):
                        pc["text"] = transform_fn(pc["text"])
                    for fc_key in ("functionCall", "function_call"):
                        if isinstance(pc.get(fc_key), dict):
                            fc = dict(pc[fc_key])
                            if "args" in fc:
                                fc["args"] = self._scan_json_value(fc["args"], transform_fn=transform_fn)
                            pc[fc_key] = fc
                    for fr_key in ("functionResponse", "function_response"):
                        if isinstance(pc.get(fr_key), dict):
                            fr = dict(pc[fr_key])
                            if "response" in fr:
                                fr["response"] = self._scan_json_value(fr["response"], transform_fn=transform_fn)
                            pc[fr_key] = fr
                    new_parts.append(pc)
                ent["parts"] = new_parts
            out.append(ent)
        return out

    def _walk_protocol_payload(self, payload: Any, *, transform_fn) -> Any:
        """Walk only allowlisted content fields in LLM protocol payloads, skipping structural metadata."""
        if isinstance(payload, str):
            return transform_fn(payload)
        if not isinstance(payload, dict):
            return payload

        out = dict(payload)
        matched_protocol_field = False

        if "system" in out and out["system"] is not None:
            matched_protocol_field = True
            out["system"] = self._scan_content_blocks(out["system"], transform_fn=transform_fn)

        if "instructions" in out and isinstance(out["instructions"], str):
            matched_protocol_field = True
            out["instructions"] = transform_fn(out["instructions"])

        for sys_key in ("systemInstruction", "system_instruction"):
            if sys_key in out and out[sys_key] is not None:
                matched_protocol_field = True
                si = out[sys_key]
                if isinstance(si, str):
                    out[sys_key] = transform_fn(si)
                elif isinstance(si, dict) and isinstance(si.get("parts"), list):
                    si_copy = dict(si)
                    si_copy["parts"] = [
                        (dict(p, text=transform_fn(p["text"])) if isinstance(p, dict) and isinstance(p.get("text"), str) else p)
                        for p in si["parts"]
                    ]
                    out[sys_key] = si_copy

        if "prompt" in out and out["prompt"] is not None:
            matched_protocol_field = True
            if isinstance(out["prompt"], str):
                out["prompt"] = transform_fn(out["prompt"])
            elif isinstance(out["prompt"], list):
                out["prompt"] = [transform_fn(x) if isinstance(x, str) else x for x in out["prompt"]]

        if "messages" in out and isinstance(out["messages"], list):
            matched_protocol_field = True
            out["messages"] = [self._scan_message(m, transform_fn=transform_fn) for m in out["messages"]]

        if "input" in out and out["input"] is not None:
            matched_protocol_field = True
            out["input"] = self._scan_responses_input(out["input"], transform_fn=transform_fn)

        if "contents" in out and isinstance(out["contents"], list):
            matched_protocol_field = True
            out["contents"] = self._scan_gemini_contents(out["contents"], transform_fn=transform_fn)

        if not matched_protocol_field:
            # Fallback for non-standard/minimal test dicts: still strictly honor content allowlist & skip protocol keys.
            for content_key in ("content", "text", "output", "thinking", "reasoning_content", "reasoning"):
                if content_key in out and out[content_key] is not None:
                    out[content_key] = self._scan_content_blocks(out[content_key], transform_fn=transform_fn)
            if "arguments" in out and isinstance(out["arguments"], str):
                out["arguments"] = self._scan_json_encoded_arguments(out["arguments"], transform_fn=transform_fn)

        return out

    def scan_payload(
        self,
        payload: Any,
        *,
        session_scope: str = "default",
        mask_map: dict[str, str] | None = None,
        reverse_map: dict[str, str] | None = None,
        redacted_values: set[str] | None = None,
        count_metrics: bool = True,
    ) -> Any:
        """Scan only content fields of `payload` and return transformed copy."""
        if self.mode == "off":
            return payload
        if count_metrics:
            with self._lock:
                self._total_scans += 1

        def _tx(s: str) -> str:
            transformed, _ = self.transform_text(
                s,
                session_scope=session_scope,
                mask_map=mask_map,
                reverse_map=reverse_map,
                redacted_values=redacted_values,
                count_metrics=count_metrics,
            )
            return transformed

        return self._walk_protocol_payload(payload, transform_fn=_tx)

    def reapply_replacements(self, payload: Any, replacements: dict[str, str]) -> Any:
        """Cheaply re-apply already-computed `original -> replacement` mappings (for failover idempotency).

        Preserves existing `{{SECRET_...}}` / `{{PII_*_...}}` placeholders and performs single-pass
        matching so short denylist terms (e.g. `SECRET`) never corrupt existing placeholders.
        """
        if not replacements:
            return payload
        ordered = [
            (orig, repl)
            for orig, repl in sorted(replacements.items(), key=lambda kv: len(kv[0]), reverse=True)
            if isinstance(orig, str) and orig
        ]
        if not ordered:
            return payload
        repl_map = dict(ordered)
        parts = [f"(?P<_ph>{PLACEHOLDER_RE.pattern})"]
        parts.extend(re.escape(orig) for orig, _ in ordered)
        combined_re = re.compile("|".join(parts))

        def _apply(s: str) -> str:
            if not isinstance(s, str) or not s:
                return s
            return combined_re.sub(
                lambda m: m.group(0) if m.group("_ph") is not None else repl_map[m.group(0)],
                s,
            )

        return self._walk_protocol_payload(payload, transform_fn=_apply)

    # -----------------------------------------------------------------------
    # Metrics & Status (Zero Secrets)
    # -----------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        with self._lock:
            total_lookups = self._cache_hits + self._cache_misses
            hit_rate = round(self._cache_hits / total_lookups, 4) if total_lookups else 0.0
            l1_avg = round(self._l1_latency_ms / self._l1_calls, 3) if self._l1_calls else 0.0
            l2_avg = round(self._l2_latency_ms / self._l2_calls, 3) if self._l2_calls else 0.0
            backend_info = None
            if self.l2_backend is not None:
                try:
                    backend_info = self.l2_backend.info()
                except Exception:
                    backend_info = {"name": type(self.l2_backend).__name__}
            return {
                "mode": self.mode,
                "rules_version": RULES_VERSION,
                "seed_source": self._seed_source,
                "hits": self._total_hits,
                "total_scans": self._total_scans,
                "hits_by_type": dict(self._hits_by_type),
                "cache_size": len(self._cache),
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "cache_hit_rate": hit_rate,
                "l1_avg_latency_ms": l1_avg,
                "l2_calls": self._l2_calls,
                "l2_avg_latency_ms": l2_avg,
                "l2_fallbacks": self._l2_fallbacks,
                "l2_errors": self._l2_errors,
                "l2_last_error": self._l2_last_error,
                "fail_mode": self.fail_mode,
                "l2_timeout_s": self.l2_timeout_s,
                "l2_backend": backend_info,
                "categories": dict(self.categories),
                "allowlist_count": len(self.allowlist),
                "denylist_count": len(self.denylist),
                "custom_labels": list(self.custom_labels),
            }

    def close(self) -> None:
        if self.l2_backend is not None:
            try:
                self.l2_backend.close()
            except Exception:
                pass
