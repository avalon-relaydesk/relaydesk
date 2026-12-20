"""Inspect working tree candidates, staged Git blobs, commit ranges, and stdin before publication."""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import urllib.parse


MAX_BYTES = 4 * 1024 * 1024
BRAND_MANIFEST_REL = Path("assets/brand/avalon/asset-manifest.json")
APP_ICON = "assets/brand/avalon/identity/logo/avalon.png"
BRAND_ASSET_WHITELIST_DIRS = {
    "assets/brand/avalon/identity/logo": (".png", 700 * 1024),
    "assets/brand/avalon/fonts": (".woff2", 500 * 1024),
    "assets/brand/avalon/characters/saber": (".webp", 600 * 1024),
    "assets/brand/avalon/scenes": (".webp", 600 * 1024),
    "assets/brand/avalon/mascot": (".webp", 250 * 1024),
}
PROPRIETARY_BRAND_ASSET_DIRS = frozenset({
    "assets/brand/avalon/characters/saber",
    "assets/brand/avalon/scenes",
    "assets/brand/avalon/mascot",
})
ALLOWED_WEBP_CHUNKS = frozenset({b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF"})
BRAND_MANIFEST_SECTIONS = ("typography_assets", "character_assets", "scene_assets", "mascot_assets", "mascot", "project_icons")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

SENSITIVE_PARTS = {
    ".relay", ".agent-mailboxes", ".release-private", ".aws", ".codex", ".agents",
    "tokens", "private", "node_modules", ".venv", ".mcp-venv", ".saber-venv",
}
SENSITIVE_FILES = {
    "identities.json", "endpoint.json", "credentials.json", "secrets.json", "feishu.json",
    "e2ee-sessions.json", "pair-pending.json", "edge-config.json", "edge-runtime.json",
    "peer-last-good.json", "hub-link.json", "gateway.json", "gateway.env",
    "gateway-prefs.json", "gateway-revocations.json", "keys.json",
    "gateway-bridge.json",
    "device.json", "desktop-prefs.json", "node_federation.key", "relay_signing.key",
}
SENSITIVE_SUFFIX = re.compile(
    r"\.(?:sqlite\w*|db)(?:[-.].*)?$|\.(?:key|pem|p12|pfx|token|zip|bundle|log|jsonl|ndjson)$",
    re.I,
)

# Built-in fallback mirror of desk/secret_patterns.py so isolated `python3 -I` runs
# from any directory (e.g. /opt/avalon-gate/probes/publication_check.py) never fail.
_FALLBACK_CREDENTIAL_PATTERNS: dict[str, re.Pattern[str]] = {
    "github_token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{22,})\b"),
    "aws_access_key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "google_api_key": re.compile(r"\b(?:AIza[0-9A-Za-z_-]{35}|ya29\.[0-9A-Za-z_-]{20,})\b"),
    "tailscale_key": re.compile(r"\btskey-(?:auth|api|client|ephemeral)-[A-Za-z0-9_-]{12,}\b"),
    "stripe_key": re.compile(r"\b(?:(?:sk|rk)_live_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{20,})\b"),
    "paddle_key": re.compile(r"\bpdl_(?:(?:live|sdbx|test)_[A-Za-z0-9_-]{16,}|[A-Za-z0-9_-]{20,})\b"),
    "creem_key": re.compile(r"\bcreem_(?:(?:live|test)_[A-Za-z0-9_-]{12,}|[A-Za-z0-9_-]{16,})\b"),
    "openrouter_key": re.compile(r"\bsk-or-v1-[A-Za-z0-9]{20,}\b"),
    "groq_key": re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),
    "perplexity_key": re.compile(r"\bpplx-[A-Za-z0-9]{20,}\b"),
    "anthropic_key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"),
    "openai_key": re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{24,}\b"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b"),
    "huggingface_token": re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
}

_CREDENTIAL_PATTERN_KEYS = tuple(_FALLBACK_CREDENTIAL_PATTERNS.keys())


def _load_credential_patterns() -> dict[str, re.Pattern[str]]:
    """Prefer shared desk.secret_patterns when importable; gracefully fall back in isolated mode."""
    try:
        from desk import secret_patterns as _sp  # type: ignore[import-not-found]
        shared = getattr(_sp, "SECRET_PATTERNS", None)
        if isinstance(shared, dict):
            merged: dict[str, re.Pattern[str]] = {}
            for key in _CREDENTIAL_PATTERN_KEYS:
                if key == "openai_key":
                    # Preserve 24+ char threshold for static file scanning (avoid 22-char synthetic fixtures)
                    merged[key] = _FALLBACK_CREDENTIAL_PATTERNS[key]
                else:
                    pat = shared.get(key)
                    merged[key] = pat if isinstance(pat, re.Pattern) else _FALLBACK_CREDENTIAL_PATTERNS[key]
            return merged
    except Exception:
        pass
    return dict(_FALLBACK_CREDENTIAL_PATTERNS)


CREDENTIAL_PATTERNS: dict[str, re.Pattern[str]] = _load_credential_patterns()
COMBINED_CREDENTIAL_RE = re.compile(
    "|".join(f"(?:{pat.pattern})" for pat in CREDENTIAL_PATTERNS.values())
)

RULES = {
    "私钥标记": re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----"
        r"|AGE-SECRET-KEY-1[0-9A-Z]{20,}"
    ),
    "服务凭据格式": COMBINED_CREDENTIAL_RE,
    "配对钥匙凭据": re.compile(r"avalon-pair://v\d+/[A-Za-z0-9_-]{40,}"),
    "原生或任务标识": re.compile(
        r"(?<![a-fA-F0-9])[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}(?![a-fA-F0-9])"
        r"|\b(?:page_|file-inline-libfile_|libfile_)[a-fA-F0-9_-]{16,}"
    ),
}

# Match both quoted and unquoted Windows/POSIX user home paths, including spaces in usernames,
# preventing prefix bypasses where a synthetic username is followed by a real name.
_QUOTED_USER_HOME_RE = re.compile(
    r"""(?:"|')(?:[A-Za-z]:[/\\]{1,2}Users[/\\]{1,2}|/Users/|/home/)([^"'/\\\r\n]{2,})"""
)
_UNQUOTED_USER_HOME_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]{1,2}Users[/\\]{1,2}|/Users/|/home/)"
    r"([A-Za-z0-9._-]+(?:[ \t]+[A-Za-z0-9._-]+)*(?=[/\\])|[A-Za-z0-9._-]{2,})"
)
USER_HOME_PATH_RE = _UNQUOTED_USER_HOME_RE

SYNTHETIC_USERNAMES = frozenset({
    "alice", "alice smith", "bob", "user", "test", "someone", "private", "secretuser",
    "demo", "example", "sample", "operator", "username", "yourname", "placeholder",
})

# Non-Users Windows drive paths (e.g. non-standard root workspace paths on local drives).
# Excludes regex character escapes such as `(?i:\b` by requiring separator not followed by regex escapes
# and requiring drive letter not preceded by `(?` or identifier chars.
_NON_USERS_DRIVE_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9_(?])([A-Za-z]):(?:\\{1,2}|/(?!/))([A-Za-z0-9._ -]{2,})(?:[/\\]|$)"""
)
SYNTHETIC_DRIVE_ROOTS = frozenset({
    "users",
    "windows",
    "program files",
    "program files (x86)",
    "program",
    "programdata",
    "avalon",
    "relaydesk",
    "exampleworkspace",
    "example",
    "demo",
    "sample",
    "test",
    "temp",
    "tmp",
    "work",
    "private",
    "elsewhere",
    "workspace",
    "project",
    "projects",
    "srv",
})

PRIVATE_HOST_IP_RE = re.compile(
    r"(?<![0-9.])("
    r"192\.168\.\d{1,3}\.\d{1,3}"
    r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}"
    r")(?:/(\d{1,2}))?(?![0-9.])"
)
WELL_KNOWN_SYNTHETIC_IPS = frozenset({
    "100.64.0.0",
    "100.100.100.100",
    "10.255.255.255",
    "192.168.122.1",
    "192.168.137.1",
    "192.168.56.1",
})

# IPv6 ULA (fc00::/7) and Link-Local (fe80::/10) scanner.
# RFC 3849 documentation prefix 2001:db8::/32 is never matched here (exempted).
PRIVATE_IPV6_RE = re.compile(
    r"(?<![0-9A-Fa-f:])("
    r"(?:f[cd][0-9a-fA-F]{2}|fe[89ab][0-9a-fA-F]):[0-9a-fA-F:]*"
    r")(?:/(\d{1,3}))?(%[A-Za-z0-9._-]+)?(?![0-9A-Fa-f:])",
    re.IGNORECASE,
)
_ULA_V6_NET = ipaddress.IPv6Network("fc00::/7")
_LINK_LOCAL_V6_NET = ipaddress.IPv6Network("fe80::/10")
_TAILSCALE_V6_NET = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
_DOC_V6_NET = ipaddress.IPv6Network("2001:db8::/32")
_SYNTHETIC_TEST_IPV6 = frozenset({
    ipaddress.IPv6Address(0xFD00_0000_0000_0000_0000_0000_0000_0001),
    ipaddress.IPv6Address(0xFC00_0000_0000_0000_0000_0000_0000_0001),
    ipaddress.IPv6Address(0xFD12_3456_789A_0000_0000_0000_0000_0001),
    ipaddress.IPv6Address(0xFE80_0000_0000_0000_0000_0000_0000_0001),
})

INTERNAL_HOST_SUFFIX_RE = re.compile(
    r"\b([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.(?:local|internal|lan|home\.arpa))\b",
    re.IGNORECASE,
)
SYNTHETIC_INTERNAL_HOSTS = frozenset({
    "threading.local",
    "avalon.local",
    "relaydesk.local",
    "google.internal",
    "metadata.google.internal",
    "ec2.internal",
    "instance-data.ec2.internal",
    "desk.lan",
    "example.local",
    "example.internal",
    "example.lan",
    "localhost.local",
    "internal.local",
    "x.local",
})

TAILNET_HOST_RE = re.compile(r"\b(tail[a-z0-9-]+\.ts\.net)\b", re.IGNORECASE)
SYNTHETIC_TAILNET_HOSTS = frozenset({
    "tailnet.ts.net",
    "tail-example.ts.net",
    "tail0000.ts.net",
    "tail1234.ts.net",
    "tail99ab.ts.net",
})

DESKTOP_HOST_RE = re.compile(r"\b(DESKTOP-[A-Z0-9]{7})\b", re.IGNORECASE)
SYNTHETIC_DESKTOP_HOSTS = frozenset({
    "desktop-example",
    "desktop-0000000",
    "desktop-test123",
})

# Unicode Bidi override/isolate (Trojan Source) + Unicode Tag steganography block (U+E0000..U+E007F).
UNICODE_STEGO_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")

# De-obfuscation candidate extractors.
_BASE64_CAND_RE = re.compile(r"(?<![A-Za-z0-9+/_-])([A-Za-z0-9+/_-]{24,512}={0,2})(?![A-Za-z0-9+/_-])")
_HEX_CAND_RE = re.compile(r"(?<![0-9A-Fa-f])(?:0x)?([0-9A-Fa-f]{32,512})(?![0-9A-Fa-f])")
_UNICODE_ESCAPE_RE = re.compile(r"(?:\\u[0-9a-fA-F]{4}|\\x[0-9a-fA-F]{2})")

_ASCII_WORD_RE = re.compile(r"^[a-z0-9_]+$")
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._@-]{1,63}|[\u4e00-\u9fff]{2,12}")


def _marker_matches(text_folded: str, marker: str) -> bool:
    if not marker:
        return False
    if len(marker) < 5 and _ASCII_WORD_RE.fullmatch(marker):
        return re.search(rf"(?<![a-z0-9_]){re.escape(marker)}(?![a-z0-9_])", text_folded) is not None
    return marker in text_folded


def parse_deny_hashes(spec: str | None = None) -> tuple[bytes, frozenset[str]]:
    """Parse `PUBLICATION_DENY_HASHES` (`salt_hex;sha256_1,sha256_2,...`) for blind CI matching."""
    raw = os.environ.get("PUBLICATION_DENY_HASHES", "") if spec is None else spec
    text = (raw or "").strip()
    if not text or ";" not in text:
        return b"", frozenset()
    salt_hex, hashes_csv = text.split(";", 1)
    salt_hex = salt_hex.strip()
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        salt = salt_hex.encode("utf-8")
    hashes = frozenset(
        h.strip().lower()
        for h in hashes_csv.split(",")
        if SHA256_RE.fullmatch(h.strip().lower())
    )
    if not salt or not hashes:
        return b"", frozenset()
    return salt, hashes


def _matches_deny_hashes(text: str, salt: bytes, hashes: frozenset[str]) -> bool:
    """Match candidate tokens/n-grams against salted SHA-256 blind denylist without logging plaintext."""
    if not salt or not hashes or not text:
        return False
    folded = text.casefold()
    seen: set[str] = set()
    for m in _TOKEN_RE.finditer(folded):
        tok = m.group(0)
        if tok not in seen:
            seen.add(tok)
            if hashlib.sha256(salt + tok.encode("utf-8")).hexdigest() in hashes:
                return True
        # Also test sub-segments split on punctuation (e.g. user@domain.com -> domain.com)
        if any(sep in tok for sep in ("@", ".", "-", "_")):
            for part in re.split(r"[@._-]+", tok):
                if len(part) >= 2 and part not in seen:
                    seen.add(part)
                    if hashlib.sha256(salt + part.encode("utf-8")).hexdigest() in hashes:
                        return True
        # CJK sliding windows of length 2..6 so phrases containing a blinded alias are caught.
        if "\u4e00" <= tok[0] <= "\u9fff" and len(tok) > 2:
            n = len(tok)
            for win in range(2, min(7, n + 1)):
                for i in range(0, n - win + 1):
                    sub = tok[i : i + win]
                    if sub not in seen:
                        seen.add(sub)
                        if hashlib.sha256(salt + sub.encode("utf-8")).hexdigest() in hashes:
                            return True
    return False


def _has_real_user_home_path(text: str) -> bool:
    for match in _QUOTED_USER_HOME_RE.finditer(text):
        username = match.group(1).strip().casefold()
        if username and username not in SYNTHETIC_USERNAMES:
            return True
    for match in _UNQUOTED_USER_HOME_RE.finditer(text):
        username = match.group(1).strip().casefold()
        if username and username not in SYNTHETIC_USERNAMES:
            return True
    return False


def _has_real_non_users_drive_path(text: str) -> bool:
    for match in _NON_USERS_DRIVE_PATH_RE.finditer(text):
        top = match.group(2).strip().rstrip("\\/").casefold()
        if not top:
            continue
        # Ignore single-letter regex escapes or synthetic placeholder roots
        if top in SYNTHETIC_DRIVE_ROOTS:
            continue
        # Ignore regex/python escape lookalikes like `i:\b...` or `c:\n...`
        if len(top) >= 2 and top[0] in {"b", "d", "s", "w", "n", "r", "t"} and not top.isalpha():
            continue
        return True
    return False


def _has_private_host_ip(text: str) -> bool:
    for match in PRIVATE_HOST_IP_RE.finditer(text):
        ip_str = match.group(1)
        prefix_len = match.group(2)
        if ip_str in WELL_KNOWN_SYNTHETIC_IPS:
            continue
        try:
            addr = ipaddress.IPv4Address(ip_str)
        except ValueError:
            continue
        if prefix_len is not None:
            # Exempt only genuine network CIDR definitions (prefix < 32 where IP equals network base,
            # e.g. 10.0.0.0/8, 192.168.0.0/16, 100.64.0.0/10); NEVER exempt /32 bare host CIDRs!
            try:
                plen = int(prefix_len)
            except ValueError:
                return True
            if 0 <= plen < 32:
                try:
                    net = ipaddress.IPv4Network(f"{ip_str}/{plen}", strict=False)
                    if net.network_address == addr:
                        continue
                except ValueError:
                    pass
            return True
        # Bare private IPv4 hosts (including .0 addresses without explicit CIDR prefix) are blocked.
        return True
    return False


def _has_private_ipv6(text: str, *, allow_test_ips: bool = False) -> bool:
    for match in PRIVATE_IPV6_RE.finditer(text):
        ip_str = match.group(1)
        prefix_len = match.group(2)
        zone = match.group(3) or ""
        try:
            addr = ipaddress.IPv6Address(ip_str)
        except ValueError:
            continue
        if addr in _DOC_V6_NET:
            continue
        if not (addr in _ULA_V6_NET or addr in _LINK_LOCAL_V6_NET):
            continue
        if prefix_len is not None:
            try:
                plen = int(prefix_len)
            except ValueError:
                return True
            if 0 <= plen < 128:
                try:
                    net = ipaddress.IPv6Network(f"{ip_str}/{plen}", strict=False)
                    if net.network_address == addr:
                        continue
                except ValueError:
                    pass
            return True
        # Exempt canonical RFC zone-index comment specimen with %eth0
        if addr == ipaddress.IPv6Address(0xFE80_0000_0000_0000_0000_0000_0000_0001) and zone.casefold() == "%eth0":
            continue
        # Tailscale IPv6 ULA hosts (fd7a:115c:a1e0::/48) are ALWAYS blocked, even in tests!
        if addr in _TAILSCALE_V6_NET:
            return True
        if allow_test_ips and addr in _SYNTHETIC_TEST_IPV6:
            continue
        return True
    return False


def _has_internal_hostname(text: str) -> str | None:
    for match in DESKTOP_HOST_RE.finditer(text):
        host = match.group(1).casefold()
        if host not in SYNTHETIC_DESKTOP_HOSTS:
            return "本机 Windows 主机名标识"
    for match in TAILNET_HOST_RE.finditer(text):
        host = match.group(1).casefold()
        if host not in SYNTHETIC_TAILNET_HOSTS:
            return "私有 Tailnet 域名"
    for match in INTERNAL_HOST_SUFFIX_RE.finditer(text):
        host = match.group(1).casefold()
        if host in SYNTHETIC_INTERNAL_HOSTS:
            continue
        if host.endswith((".example.local", ".example.internal", ".example.lan")):
            continue
        return "内网或本地主机域名"
    return None


def _has_unicode_stego(text: str) -> bool:
    return UNICODE_STEGO_RE.search(text) is not None


def _is_mostly_printable(text: str) -> bool:
    if not text:
        return False
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
    return (printable / len(text)) >= 0.85


def _deobfuscate_candidates(text: str) -> list[str]:
    """Decode Base64, Hex, double-URL-encoded, and \\uXXXX/\\xXX obfuscated payloads for rescan."""
    decoded: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        if len(val) >= 12 and val not in seen and _is_mostly_printable(val):
            seen.add(val)
            decoded.append(val)

    # 1. URL double-decoding
    if "%" in text:
        once = urllib.parse.unquote(text)
        twice = urllib.parse.unquote(once)
        if twice != text:
            _add(twice)

    # 2. \uXXXX / \xXX escape decoding
    if _UNICODE_ESCAPE_RE.search(text):
        def _unescape_match(m: re.Match[str]) -> str:
            tok = m.group(0)
            try:
                return chr(int(tok[2:], 16))
            except ValueError:
                return tok

        unescaped = _UNICODE_ESCAPE_RE.sub(_unescape_match, text)
        if unescaped != text:
            _add(unescaped)

    # 3. Hex-encoded payloads (skip obvious SHA-256 digests that decode to non-printable bytes)
    for m in _HEX_CAND_RE.finditer(text):
        hx = m.group(1)
        if len(hx) % 2 != 0:
            continue
        try:
            raw = bytes.fromhex(hx)
            s = raw.decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        if len(s) >= 16:
            _add(s)

    # 4. Base64 / Base64URL payloads
    for m in _BASE64_CAND_RE.finditer(text):
        b64 = m.group(1)
        # Skip plain hex strings already handled above or pure lowercase words
        if b64.isalpha() and (b64.islower() or b64.isupper()):
            continue
        pad = (-len(b64)) % 4
        padded = b64 + ("=" * pad)
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                raw = decoder(padded.encode("ascii"))
                s = raw.decode("utf-8")
            except (binascii.Error, ValueError, UnicodeDecodeError):
                continue
            if len(s) >= 12:
                _add(s)
                break

    return decoded


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args])


def local_markers(root):
    """Use local source-of-truth values as deny markers without reporting their values."""
    state = root / ".relay"
    result = set()
    roster = state / "identities.json"
    if roster.is_file() and not roster.is_symlink():
        try:
            entries = json.loads(roster.read_text(encoding="utf-8-sig"))
            if isinstance(entries, dict):
                for actor, info in entries.items():
                    if isinstance(info, dict) and info.get("role") == "user":
                        result.update(
                            x for x in [actor, info.get("name")]
                            if isinstance(x, str)
                            and x.casefold() not in {"owner", "user", "机主", "用户"}
                            and len(x) >= 2
                        )
        except (OSError, ValueError, TypeError):
            pass
    endpoint = state / "pairing" / "endpoint.json"
    if endpoint.is_file() and not endpoint.is_symlink():
        try:
            routing = json.loads(endpoint.read_text(encoding="utf-8-sig"))
            if isinstance(routing, dict):
                for value in (routing.get("address"), routing.get("cidr")):
                    if value and not ipaddress.ip_network(str(value), strict=False).is_loopback:
                        result.add(str(value))
        except (OSError, ValueError, TypeError):
            pass
    token_dir = state / "tokens"
    if token_dir.is_dir():
        try:
            for token in token_dir.iterdir():
                try:
                    if token.is_file() and not token.is_symlink() and token.stat().st_size < 4096:
                        secret = token.read_text(encoding="utf-8-sig").strip()
                        if len(secret) >= 24:
                            result.add(secret)
                except OSError:
                    continue
        except OSError:
            pass
    for secret_json in (state / "feishu.json", state / "e2ee-sessions.json", state / "edge-config.json"):
        if not secret_json.is_file() or secret_json.is_symlink():
            continue
        try:
            if secret_json.stat().st_size > 256 * 1024:
                continue
            parsed = json.loads(secret_json.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        stack = [parsed]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                for k, v in cur.items():
                    k_low = str(k).casefold()
                    if isinstance(v, str) and len(v.strip()) >= 24 and any(
                        tok in k_low for tok in ("secret", "token", "key", "password", "cipher")
                    ):
                        result.add(v.strip())
                    elif isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(cur, list):
                stack.extend(cur)
    for gw_env in (
        state / "gateway.env",
        state / "model-profiles" / "secrets.env",
        state / "model-profiles" / "gateway.env",
    ):
        if not gw_env.is_file() or gw_env.is_symlink():
            continue
        try:
            if gw_env.stat().st_size < 65536:
                for line in gw_env.read_text(encoding="utf-8-sig").splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#") or "=" not in stripped:
                        continue
                    _, val = stripped.split("=", 1)
                    val = val.strip()
                    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                        inner = val[1:-1]
                        try:
                            unescaped = json.loads(val)
                        except ValueError:
                            unescaped = inner.replace('\\"', '"').replace("\\\\", "\\")
                        for cand in (inner, unescaped):
                            if isinstance(cand, str) and len(cand) >= 24:
                                result.add(cand)
                    else:
                        val = val.strip("'")
                        if len(val) >= 24:
                            result.add(val)
        except OSError:
            pass
    privacy_seed = state / "model-profiles" / "privacy-seed.key"
    if privacy_seed.is_file() and not privacy_seed.is_symlink():
        try:
            if privacy_seed.stat().st_size < 4096:
                seed_val = privacy_seed.read_text(encoding="utf-8-sig").strip()
                if len(seed_val) >= 24:
                    result.add(seed_val)
        except OSError:
            pass
    marker_file = root / ".release-private" / "publication-markers.txt"
    if marker_file.is_file() and not marker_file.is_symlink():
        try:
            result.update(
                line.strip()
                for line in marker_file.read_text(encoding="utf-8-sig").splitlines()
                if line.strip()
            )
        except OSError:
            pass
    return {s.casefold() for s in result if s}


def path_issue(path):
    name = path.name
    name_folded = name.casefold()
    parts_folded = tuple(part.casefold() for part in path.parts)
    if "备注-" in str(path) or any("备注-" in part for part in path.parts):
        return "私有备注文件"
    is_env_file = (
        (name_folded.startswith(".env") or name_folded.endswith(".env"))
        and name_folded not in {".env.example", ".env.sample"}
    )
    if (
        set(parts_folded) & SENSITIVE_PARTS
        or name_folded in SENSITIVE_FILES
        or SENSITIVE_SUFFIX.search(name)
        or is_env_file
    ):
        return "运行数据或凭据路径"
    if (
        parts_folded[0:2] == ("docs", "evidence")
        or parts_folded[0:2] == ("docs", "handoffs")
        or (
            parts_folded[:1] == ("docs",)
            and (
                name_folded.startswith(("任务书", "v0."))
                or name_folded.endswith(("-evidence.md", "-acceptance.md"))
            )
        )
    ):
        return "原始材料或现场证据"
    return None


def check_text(
    raw,
    markers,
    *,
    markdown=False,
    allow_test_ips=False,
    deny_hashes: tuple[bytes, frozenset[str]] | None = None,
):
    if len(raw) > MAX_BYTES or b"\0" in raw:
        return {"二进制或超大文件，需单独审阅"}
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {"非 UTF-8 文件，需单独审阅"}
    # Official public standard PDFs use UUID filenames. Exempt only their URL
    # form in Markdown; the same identifier in another context is still reviewed.
    scan = (
        re.sub(r"https://www\.isc\.org\.cn/profile/[0-9]{4}/[0-9]{2}/[0-9]{2}/[a-f0-9-]{36}\.pdf", "", content)
        if markdown
        else content
    )
    reasons = {label for label, pattern in RULES.items() if pattern.search(scan)}
    if _has_real_user_home_path(scan):
        reasons.add("本机用户目录路径")
    if _has_real_non_users_drive_path(scan):
        reasons.add("非 Users 本机盘符路径")
    if not allow_test_ips and _has_private_host_ip(scan):
        reasons.add("私网或 Tailscale IP 地址")
    if _has_private_ipv6(scan, allow_test_ips=allow_test_ips):
        reasons.add("私网或 Tailscale IPv6 地址")
    host_reason = _has_internal_hostname(scan)
    if host_reason:
        reasons.add(host_reason)
    if _has_unicode_stego(content):
        reasons.add("包含 Unicode Bidi 或 Tag 隐写控制字符")

    folded = content.casefold()
    if any(_marker_matches(folded, marker) for marker in markers):
        reasons.add("与本机私有标记匹配")

    salt, hashes = parse_deny_hashes() if deny_hashes is None else deny_hashes
    if hashes and _matches_deny_hashes(content, salt, hashes):
        reasons.add("与盲化私有黑名单匹配")

    # De-obfuscate Base64 / Hex / double-URL / \uXXXX payloads and rescan for hidden secrets.
    for decoded in _deobfuscate_candidates(scan):
        if RULES["私钥标记"].search(decoded) or RULES["服务凭据格式"].search(decoded) or RULES["配对钥匙凭据"].search(decoded):
            reasons.add("混淆编码中的敏感凭据或标记")
            break
        dec_folded = decoded.casefold()
        if any(_marker_matches(dec_folded, marker) for marker in markers):
            reasons.add("混淆编码中的敏感凭据或标记")
            break
        if hashes and _matches_deny_hashes(decoded, salt, hashes):
            reasons.add("混淆编码中的敏感凭据或标记")
            break

    return reasons


def load_brand_asset_whitelist(manifest_raw):
    """Parse assets/brand/avalon/asset-manifest.json into an allowlisted relative-path map."""
    if not manifest_raw:
        return {}
    try:
        manifest = json.loads(manifest_raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(manifest, dict):
        return {}
    entries = {}
    for section in BRAND_MANIFEST_SECTIONS:
        items = manifest.get(section)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            rel = raw_path.replace("\\", "/").strip()
            p = Path(rel)
            if ".." in p.parts:
                continue
            rule = BRAND_ASSET_WHITELIST_DIRS.get(p.parent.as_posix())
            if rule and p.suffix.lower() == rule[0]:
                entries[rel] = item
    return entries


def is_brand_whitelist_candidate(path):
    """Allow just the named PNG. Other brand files follow their directory policy."""
    p = Path(path)
    if p.suffix.lower() == ".png":
        return p.as_posix() == APP_ICON
    return p.parent.as_posix() in BRAND_ASSET_WHITELIST_DIRS and p.suffix.lower() in {".webp", ".woff2"}


def _brand_magic_ok(ext, raw):
    low = ext.lower()
    if low == ".png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if low == ".webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    if low == ".woff2":
        return len(raw) >= 48 and raw[:4] == b"wOF2"
    return False


def validate_webp_strict(raw: bytes) -> set[str]:
    """Strict RIFF chunk whitelist for WebP: allow ONLY VP8 /VP8L/VP8X/ALPH/ANIM/ANMF, 0 trailing bytes."""
    reasons: set[str] = set()
    total = len(raw)
    if total < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        reasons.add("白名单资源魔数与扩展名不匹配")
        return reasons
    riff_size = int.from_bytes(raw[4:8], "little")
    if riff_size + 8 != total:
        reasons.add("白名单图片包含非白名单 RIFF 块或尾随字节")
        return reasons

    pos = 12
    chunk_count = 0
    while pos + 8 <= total:
        fourcc = raw[pos : pos + 4]
        chunk_size = int.from_bytes(raw[pos + 4 : pos + 8], "little")
        data_start = pos + 8
        data_end = data_start + chunk_size
        if data_end > total:
            reasons.add("白名单图片包含非白名单 RIFF 块或尾随字节")
            return reasons
        if fourcc in {b"EXIF", b"XMP "}:
            reasons.add("白名单图片元数据包含敏感或本机信息")
        elif fourcc not in ALLOWED_WEBP_CHUNKS:
            reasons.add("白名单图片包含非白名单 RIFF 块或尾随字节")
        step = chunk_size + (chunk_size & 1)
        if data_start + step > total:
            reasons.add("白名单图片包含非白名单 RIFF 块或尾随字节")
            return reasons
        pos = data_start + step
        chunk_count += 1

    if pos != total or chunk_count == 0:
        reasons.add("白名单图片包含非白名单 RIFF 块或尾随字节")
    return reasons


def validate_woff2_strict(raw: bytes) -> set[str]:
    """Validate 48-byte WOFF2 header magic (`wOF2`) and exact declared length == len(raw)."""
    if len(raw) < 48 or raw[:4] != b"wOF2":
        return {"白名单资源魔数与扩展名不匹配"}
    declared_length = struct.unpack_from(">I", raw, 8)[0]
    if declared_length != len(raw):
        return {"白名单 WOFF2 头部 length 与文件字节数不一致"}
    return set()


def _scan_webp_metadata(raw: bytes, markers=()) -> bool:
    """Backward-compatible helper: return True if WebP fails strict chunk whitelist or contains metadata."""
    return bool(validate_webp_strict(raw))


def validate_project_icon(raw: bytes) -> set[str]:
    """The approved image is a 1024px RGB PNG. Reject all metadata and trailing data."""
    problem = {"项目图标必须为无附加元数据的 1024×1024 RGB PNG"}
    if not _brand_magic_ok(".png", raw):
        return problem
    pos = 8
    data_seen = False
    while pos + 12 <= len(raw):
        size, tag = struct.unpack_from(">I4s", raw, pos)
        end = pos + 8 + size
        if end + 4 > len(raw) or binascii.crc32(raw[pos + 4:end]) != struct.unpack_from(">I", raw, end)[0]:
            return problem
        if pos == 8:
            if tag != b"IHDR" or raw[pos + 8:end] != struct.pack(">IIBBBBB", 1024, 1024, 8, 2, 0, 0, 0):
                return problem
        elif tag == b"IDAT" and size:
            data_seen = True
        elif tag == b"IEND" and not size and data_seen and end + 4 == len(raw):
            return set()
        else:
            return problem
        pos = end + 4
    return problem


def check_whitelisted_brand_asset(path, raw, whitelist, *, markers=(), foss_mode: bool = False):
    """Require trusted manifest digests and strict per-format checks."""
    p = Path(path)
    parent = p.parent.as_posix()
    ext = p.suffix.lower()
    rule = BRAND_ASSET_WHITELIST_DIRS.get(parent)
    if rule is None or ext != rule[0]:
        return {"路径不在允许的品牌二进制白名单目录内"}
    if ext == ".png" and (p.as_posix() != APP_ICON or foss_mode):
        return {"此路径或无品牌分发模式禁止项目 PNG 图标"}

    if foss_mode and parent in PROPRIETARY_BRAND_ASSET_DIRS:
        return {"Pure FOSS 模式下禁止包含专有品牌美术 WebP 资产"}

    expected_ext, max_bytes = rule
    rel = p.as_posix()
    entry = whitelist.get(rel) if isinstance(whitelist, dict) else None
    if not isinstance(entry, dict):
        return {"白名单目录资源未在 asset-manifest.json 登记"}

    reasons = set()
    if not _brand_magic_ok(expected_ext, raw):
        reasons.add("白名单资源魔数与扩展名不匹配")
    if len(raw) == 0 or len(raw) > max_bytes:
        reasons.add(f"白名单资源体积超出上限（>{max_bytes // 1024} KiB）")

    expected_sha = entry.get("sha256")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if (
        not isinstance(expected_sha, str)
        or not SHA256_RE.fullmatch(expected_sha.lower())
        or actual_sha != expected_sha.lower()
    ):
        reasons.add("白名单资源 SHA-256 与 asset-manifest.json 不一致")

    if "bytes" in entry and entry.get("bytes") != len(raw):
        reasons.add("白名单资源字节数与 asset-manifest.json 不一致")

    lic = entry.get("license")
    if not isinstance(lic, str) or not lic.strip():
        reasons.add("白名单资源缺少 license 声明")

    if expected_ext == ".png":
        if lic != "LicenseRef-Avalon-Logo":
            reasons.add("项目标志许可声明不符")
        reasons.update(validate_project_icon(raw))
    elif expected_ext == ".webp" and _brand_magic_ok(expected_ext, raw):
        reasons.update(validate_webp_strict(raw))
    elif expected_ext == ".woff2" and _brand_magic_ok(expected_ext, raw):
        reasons.update(validate_woff2_strict(raw))

    return reasons


def _load_staged_blobs(root, oids):
    """Fetch sizes and contents (for <= MAX_BYTES) of staged Git blobs in two batched git calls."""
    unique_oids = sorted(set(oids))
    if not unique_oids:
        return {}, {}
    query = b"".join(oid + b"\n" for oid in unique_oids)
    size_proc = subprocess.run(
        ["git", "-C", str(root), "cat-file", "--batch-check=%(objectname) %(objectsize)"],
        input=query,
        capture_output=True,
        check=True,
    )
    sizes = {}
    for line in size_proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            sizes[parts[0]] = int(parts[1])

    small_oids = [oid for oid in unique_oids if oid in sizes and sizes[oid] <= MAX_BYTES]
    blobs = {}
    if small_oids:
        blob_proc = subprocess.run(
            ["git", "-C", str(root), "cat-file", "--batch"],
            input=b"".join(oid + b"\n" for oid in small_oids),
            capture_output=True,
            check=True,
        )
        raw_out = blob_proc.stdout
        pos = 0
        total = len(raw_out)
        for oid in small_oids:
            nl = raw_out.find(b"\n", pos)
            if nl == -1:
                break
            header = raw_out[pos:nl].split()
            pos = nl + 1
            if len(header) >= 3 and header[2].isdigit():
                length = int(header[2])
                blobs[oid] = raw_out[pos : pos + length]
                pos = min(total, pos + length + 1)
    return sizes, blobs


def check(
    root,
    *,
    foss_mode: bool = False,
    trusted_manifest: Path | None = None,
    deny_hashes: tuple[bytes, frozenset[str]] | None = None,
):
    root = Path(root)
    markers = local_markers(root)
    parsed_deny = parse_deny_hashes() if deny_hashes is None else deny_hashes
    candidates = {Path(os.fsdecode(p)) for p in git(root, "ls-files", "-coz", "--exclude-standard").split(b"\0") if p}
    ignored = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "--no-index", "-z", "--stdin"],
        input=b"".join(os.fsencode(p) + b"\0" for p in candidates),
        capture_output=True,
    )
    if ignored.returncode not in (0, 1):
        raise RuntimeError("无法核对已暂存项目的忽略规则")
    forced = {Path(os.fsdecode(p)) for p in ignored.stdout.split(b"\0") if p}
    problems = set()
    checked = set()
    staged = {}
    for item in git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if item:
            metadata, name = item.split(b"\t", 1)
            staged.setdefault(Path(os.fsdecode(name)), []).append(metadata.split())

    staged_oids = []
    for path in candidates:
        if path in forced or path_issue(path):
            continue
        for mode, oid, stage in staged.get(path, []):
            if mode in (b"100644", b"100755") and stage == b"0":
                staged_oids.append(oid)
    for mode, oid, stage in staged.get(BRAND_MANIFEST_REL, []):
        if mode in (b"100644", b"100755") and stage == b"0":
            staged_oids.append(oid)
    staged_sizes, staged_blobs = _load_staged_blobs(root, staged_oids)

    manifest_disk = root / BRAND_MANIFEST_REL
    trusted_manifest_bytes: bytes | None = None
    if trusted_manifest is not None:
        tm_path = Path(trusted_manifest)
        if not tm_path.is_file() or tm_path.is_symlink():
            problems.add((BRAND_MANIFEST_REL, "trusted-manifest-missing-or-invalid"))
            worktree_whitelist = {}
            staged_whitelist = {}
        else:
            trusted_manifest_bytes = tm_path.read_bytes()
            trusted_norm = trusted_manifest_bytes.replace(b"\r\n", b"\n")
            worktree_whitelist = load_brand_asset_whitelist(trusted_manifest_bytes)
            staged_whitelist = worktree_whitelist
            # Block same-PR self-signing mutation of asset-manifest.json against trusted baseline!
            if manifest_disk.is_file() and not manifest_disk.is_symlink():
                if manifest_disk.read_bytes().replace(b"\r\n", b"\n") != trusted_norm:
                    problems.add((BRAND_MANIFEST_REL, "brand-manifest-mutation-requires-owner"))
            for mode, oid, stage in staged.get(BRAND_MANIFEST_REL, []):
                if mode in (b"100644", b"100755") and stage == b"0":
                    staged_raw = staged_blobs.get(oid)
                    if staged_raw is not None and staged_raw.replace(b"\r\n", b"\n") != trusted_norm:
                        problems.add((BRAND_MANIFEST_REL, "暂存区：brand-manifest-mutation-requires-owner"))
                    break
    else:
        worktree_whitelist = (
            load_brand_asset_whitelist(manifest_disk.read_bytes())
            if manifest_disk.is_file() and not manifest_disk.is_symlink()
            else {}
        )
        staged_whitelist = {}
        for mode, oid, stage in staged.get(BRAND_MANIFEST_REL, []):
            if mode in (b"100644", b"100755") and stage == b"0":
                staged_whitelist = load_brand_asset_whitelist(staged_blobs.get(oid))
                break

    for path in sorted(candidates):
        path_folded = str(path).casefold()
        if any(_marker_matches(path_folded, marker) for marker in markers):
            problems.add((path, "文件名与本机私有标记匹配"))
        if parsed_deny[1] and _matches_deny_hashes(str(path), parsed_deny[0], parsed_deny[1]):
            problems.add((path, "文件名与盲化私有黑名单匹配"))
        problem = "包含本机忽略项" if path in forced else path_issue(path)
        if problem:
            problems.add((path, problem))
            continue
        is_brand_cand = is_brand_whitelist_candidate(path)
        is_md = path.suffix.casefold() == ".md"
        is_test_file = bool(path.parts and path.parts[0].casefold() == "tests")
        disk = root / path
        if disk.is_symlink():
            problems.add((path, "符号链接，需单独审阅"))
        elif disk.is_file():
            checked.add(path)
            with disk.open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
            if is_brand_cand:
                issues = check_whitelisted_brand_asset(
                    path, raw, worktree_whitelist, markers=markers, foss_mode=foss_mode
                )
            else:
                issues = check_text(
                    raw,
                    markers,
                    markdown=is_md,
                    allow_test_ips=is_test_file,
                    deny_hashes=parsed_deny,
                )
            problems.update((path, issue) for issue in issues)
        for mode, oid, stage in staged.get(path, []):
            if mode not in (b"100644", b"100755") or stage != b"0":
                problems.add((path, "特殊 Git 条目或未解决合并"))
                continue
            checked.add(path)
            blob_size = staged_sizes.get(oid)
            if blob_size is None or blob_size > MAX_BYTES:
                problems.add((path, "暂存文件过大，需单独审阅"))
            else:
                blob = staged_blobs.get(oid, b"")
                if is_brand_cand:
                    issues = check_whitelisted_brand_asset(
                        path, blob, staged_whitelist, markers=markers, foss_mode=foss_mode
                    )
                else:
                    issues = check_text(
                        blob,
                        markers,
                        markdown=is_md,
                        allow_test_ips=is_test_file,
                        deny_hashes=parsed_deny,
                    )
                problems.update((path, "暂存区：" + issue) for issue in issues)
    return checked, problems


def check_commit_range(
    root: Path,
    commit_range: str,
    *,
    foss_mode: bool = False,
    trusted_manifest: Path | None = None,
    deny_hashes: tuple[bytes, frozenset[str]] | None = None,
):
    """Scan all commits/blobs introduced in a git revision range (e.g. origin/main..HEAD)."""
    root = Path(root)
    markers = local_markers(root)
    parsed_deny = parse_deny_hashes() if deny_hashes is None else deny_hashes
    problems: set[tuple[Path, str]] = set()
    checked: set[Path] = set()

    if trusted_manifest is not None and Path(trusted_manifest).is_file():
        whitelist = load_brand_asset_whitelist(Path(trusted_manifest).read_bytes())
    else:
        manifest_disk = root / BRAND_MANIFEST_REL
        whitelist = (
            load_brand_asset_whitelist(manifest_disk.read_bytes())
            if manifest_disk.is_file() and not manifest_disk.is_symlink()
            else {}
        )

    commits = [
        line.strip()
        for line in git(root, "rev-list", commit_range).decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    for sha in commits:
        raw_diff = git(root, "diff-tree", "--no-commit-id", "--name-status", "-r", "-z", sha)
        tokens = [os.fsdecode(t) for t in raw_diff.split(b"\0") if t]
        idx = 0
        while idx < len(tokens):
            status = tokens[idx]
            idx += 1
            if status.startswith(("R", "C")):
                if idx + 1 >= len(tokens):
                    break
                rel_str = tokens[idx + 1]
                idx += 2
            else:
                if idx >= len(tokens):
                    break
                rel_str = tokens[idx]
                idx += 1
            if status == "D":
                continue
            rel = Path(rel_str)
            checked.add(rel)
            p_issue = path_issue(rel)
            if p_issue:
                problems.add((rel, f"{sha[:8]}:{p_issue}"))
                continue
            try:
                blob = git(root, "show", f"{sha}:{rel.as_posix()}")
            except subprocess.CalledProcessError:
                continue
            if is_brand_whitelist_candidate(rel):
                issues = check_whitelisted_brand_asset(
                    rel, blob, whitelist, markers=markers, foss_mode=foss_mode
                )
            else:
                is_md = rel.suffix.casefold() == ".md"
                is_test_file = bool(rel.parts and rel.parts[0].casefold() == "tests")
                issues = check_text(
                    blob,
                    markers,
                    markdown=is_md,
                    allow_test_ips=is_test_file,
                    deny_hashes=parsed_deny,
                )
            for issue in issues:
                problems.add((rel, f"{sha[:8]}:{issue}"))
    return checked, problems


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pre-publication privacy, secret, supply-chain and brand asset gate."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Target Git repository root to scan (defaults to git toplevel of CWD).",
    )
    parser.add_argument(
        "--scan-stdin",
        action="store_true",
        help="Scan UTF-8 text from stdin (for PR body / AI comment DLP checks).",
    )
    parser.add_argument(
        "--commit-range",
        type=str,
        default=None,
        help="Scan files introduced across a Git commit range (e.g. origin/main..HEAD).",
    )
    parser.add_argument(
        "--foss-mode",
        action="store_true",
        help="Enforce Pure FOSS Build Mode (reject proprietary non-FOSS brand WebP assets).",
    )
    parser.add_argument(
        "--trusted-manifest",
        type=Path,
        default=None,
        help="Path to trusted origin/main asset-manifest.json (blocks same-PR self-signing).",
    )
    return parser


def main(argv: list[str] | None = None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    args = build_arg_parser().parse_args(argv)
    deny_hashes = parse_deny_hashes()

    if args.scan_stdin:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        markers = local_markers(args.repo_root) if args.repo_root is not None else set()
        issues = check_text(raw, markers, markdown=True, allow_test_ips=False, deny_hashes=deny_hashes)
        for reason in sorted(issues):
            print(f"<stdin>  {reason}")
        print(f"stdin DLP 审查完成，发现 {len(issues)} 项需处理。")
        return int(bool(issues))

    if args.repo_root is not None:
        root = args.repo_root.resolve()
    else:
        root = Path(os.fsdecode(git(Path.cwd(), "rev-parse", "--show-toplevel")).strip())

    if args.commit_range:
        checked, problems = check_commit_range(
            root,
            args.commit_range,
            foss_mode=args.foss_mode,
            trusted_manifest=args.trusted_manifest,
            deny_hashes=deny_hashes,
        )
    else:
        checked, problems = check(
            root,
            foss_mode=args.foss_mode,
            trusted_manifest=args.trusted_manifest,
            deny_hashes=deny_hashes,
        )
    for path, reason in sorted(problems):
        print(f"{path}  {reason}")
    print(f"审查 {len(checked)} 份工作区或暂存候选，发现 {len(problems)} 项需处理。")
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
