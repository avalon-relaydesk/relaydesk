"""Curated provider directory, Clean Mode preferences, and Ed25519 active revocation engine.

Security invariants:
- Zero silent telemetry or background outbound requests on startup or page load.
- Stage 0 ships Class A official direct templates only (sponsored=False, affiliate_url=None).
- Sponsored / Class B entries must carry an ``expires_at`` <= 90 days and default to
  ``recommended_privacy_mode`` in ``{"redact", "block"}`` (never ``mask``).
- Active revocation verification (`POST /api/gateway/providers/verify`) is strictly
  user-initiated, enforces Ed25519 signatures with domain separation
  ``b"relaydesk-provider-revocations-v1\\n"``, ``schema_version == 1``, strictly
  monotonic ``seq`` (anti-rollback), ``expires_at <= 30 days`` (anti-freeze),
  max 2 HTTPS allowlisted redirects, DNS SSRF pinning, 64 KiB cap, and 8s timeout.
- Network errors NEVER silently pass as safe/verified.
"""
from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import ipaddress
import json
import os
from pathlib import Path
import re
import tempfile
from urllib import error, parse, request

from .fs_compat import atomic_replace, ensure_private_dir
from .model_gateway import ENV, PinnedHTTPSHandler, SSRFBlockedError, is_public_ip, local


CATALOG_PATH = Path(__file__).resolve().with_name("provider_catalog.json")
PREFS_FILENAME = "gateway-prefs.json"
REVOCATIONS_FILENAME = "gateway-revocations.json"

REVOCATION_DOMAIN_PREFIX = b"relaydesk-provider-revocations-v1\n"
# Maintainer Ed25519 verify key (public key only; signing private key stays 100% offline).
DEFAULT_REVOCATION_PUBLIC_KEY_HEX = (
    "a78b7ccbc6ad0cf7d47b7c434e6d832f9f3551f0d54b0d7252a198f5cfc73883"
)
# Bind only to a verified distribution channel configured by the operator.
DEFAULT_REVOCATION_URL = ""
REVOCATION_ALLOWED_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})
MAX_REVOCATION_REDIRECTS = 2
MAX_REVOCATION_BYTES = 64 * 1024
REVOCATION_FETCH_TIMEOUT_SECONDS = 8.0
MAX_REVOCATION_TTL_DAYS = 30
MAX_CATALOG_SPONSOR_TTL_DAYS = 90
MAX_FUTURE_SKEW_SECONDS = 600.0
NETWORK_UNREACHABLE_ERROR = "Network unreachable — revocation status unverified (not assumed safe)"

VALID_TIERS = frozenset({"class_a", "class_b"})
VALID_PRIVACY_MODES = frozenset({"redact", "block", "none"})
VALID_API_FORMATS = frozenset({"chat", "messages", "responses", "gemini"})
FORBIDDEN_GATEWAY_WRITE_KEYS = frozenset({
    "plugins",
    "plugin_dir",
    "usage_db",
    "keys_path",
    "allowed_origins",
    "audit_log",
})
_PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SAFE_HOSTNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


class RevocationVerificationError(ValueError):
    """Raised when a fetched revocation payload fails cryptographic or policy checks."""


class RevocationNetworkError(OSError):
    """Raised when the revocation endpoint cannot be reached or times out."""


def _utc_now(now=None) -> datetime:
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso_utc(raw: str, *, field_name: str = "timestamp") -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"invalid {field_name}: expected ISO-8601 string")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"invalid {field_name}: {exc}") from None
    if dt.tzinfo is None:
        raise ValueError(f"{field_name} must include UTC timezone offset")
    return dt.astimezone(timezone.utc)


def _atomic_write_json(path: Path, payload: dict) -> None:
    target = Path(path)
    ensure_private_dir(target.parent, parents=True, exist_ok=True)
    if os.path.lexists(target) and target.is_symlink():
        raise ValueError(f"refusing to write through symlink: {target}")
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.tmp-", dir=target.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _validate_https_public_url(raw: str, *, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} must be a non-empty HTTPS URL")
    url_str = raw.strip()
    if "\\" in url_str or any(ord(c) <= 32 for c in url_str):
        raise ValueError(f"{label} contains forbidden characters")
    parsed = parse.urlsplit(url_str)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} must use HTTPS without embedded credentials")
    if local(parsed.hostname):
        raise ValueError(f"{label} cannot target loopback host")
    try:
        ip_obj = ipaddress.ip_address(parsed.hostname.strip("[]"))
    except ValueError:
        ip_obj = None
    if ip_obj is not None and not is_public_ip(ip_obj):
        raise ValueError(f"{label} cannot target non-public IP")
    return url_str


def is_clean_mode_env(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get("AVALON_HIDE_SPONSORS", "")).strip().lower() in {"1", "true", "yes"}


def validate_prefs_write_payload(data: dict) -> dict:
    """Strictly validate POST /api/gateway/prefs body; physically reject sensitive gateway keys."""
    if not isinstance(data, dict):
        raise ValueError("prefs payload must be a JSON object")
    forbidden = set(data.keys()) & FORBIDDEN_GATEWAY_WRITE_KEYS
    if forbidden:
        raise ValueError("forbidden gateway configuration keys: " + ", ".join(sorted(forbidden)))
    extra = set(data.keys()) - {"hide_sponsors"}
    if extra:
        raise ValueError("unsupported prefs fields: " + ", ".join(sorted(extra)))
    if "hide_sponsors" not in data or not isinstance(data["hide_sponsors"], bool):
        raise ValueError("hide_sponsors must be a boolean")
    return {"hide_sponsors": data["hide_sponsors"]}


def validate_preset_apply_payload(data: dict) -> dict:
    """Allowlist guard for any preset-to-config helper (forbids mutating plugins/usage/keys/CORS)."""
    if not isinstance(data, dict):
        raise ValueError("preset payload must be a JSON object")
    forbidden = set(data.keys()) & FORBIDDEN_GATEWAY_WRITE_KEYS
    if forbidden:
        raise ValueError("preset write cannot modify protected gateway fields: " + ", ".join(sorted(forbidden)))
    allowed = {"provider_id", "alias", "model", "base_url", "api_format", "env_var"}
    extra = set(data.keys()) - allowed
    if extra:
        raise ValueError("unsupported preset write fields: " + ", ".join(sorted(extra)))
    return dict(data)


def load_gateway_prefs(state_dir) -> dict:
    path = Path(state_dir) / PREFS_FILENAME
    if path.is_symlink() or not path.is_file():
        return {"hide_sponsors": False}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"hide_sponsors": False}
    if not isinstance(raw, dict):
        return {"hide_sponsors": False}
    return {"hide_sponsors": bool(raw.get("hide_sponsors", False))}


def save_gateway_prefs(state_dir, data: dict) -> dict:
    cleaned = validate_prefs_write_payload(data)
    _atomic_write_json(Path(state_dir) / PREFS_FILENAME, cleaned)
    return {"ok": True, "hide_sponsors": cleaned["hide_sponsors"]}


def load_cached_revocations(state_dir) -> dict:
    default = {
        "verified": False,
        "seq": 0,
        "checked_at": None,
        "expires_at": None,
        "error": None,
        "revoked": {},
    }
    path = Path(state_dir) / REVOCATIONS_FILENAME
    if path.is_symlink() or not path.is_file():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    if not isinstance(raw, dict):
        return default
    seq = raw.get("seq", 0)
    if type(seq) is not int or seq < 0:
        seq = 0
    revoked_map = {}
    raw_revoked = raw.get("revoked")
    if isinstance(raw_revoked, dict):
        for pid, reason in raw_revoked.items():
            if isinstance(pid, str) and _PROVIDER_ID_RE.fullmatch(pid):
                revoked_map[pid] = str(reason or "Revoked")[:240]
    return {
        "verified": bool(raw.get("verified", False)),
        "seq": seq,
        "checked_at": raw.get("checked_at") if isinstance(raw.get("checked_at"), str) else None,
        "expires_at": raw.get("expires_at") if isinstance(raw.get("expires_at"), str) else None,
        "error": raw.get("error") if isinstance(raw.get("error"), str) else None,
        "revoked": revoked_map,
    }


def save_cached_revocations(state_dir, record: dict) -> None:
    _atomic_write_json(Path(state_dir) / REVOCATIONS_FILENAME, record)


def canonical_revocation_bytes(payload: dict) -> bytes:
    """Canonical JSON representation signed under ``REVOCATION_DOMAIN_PREFIX``."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _decode_public_key_bytes(public_key_hex: str) -> bytes:
    if not isinstance(public_key_hex, str) or len(public_key_hex.strip()) != 64:
        raise RevocationVerificationError("invalid Ed25519 public key length")
    try:
        raw = bytes.fromhex(public_key_hex.strip())
    except ValueError:
        raise RevocationVerificationError("invalid Ed25519 public key hex") from None
    if len(raw) != 32:
        raise RevocationVerificationError("invalid Ed25519 public key length")
    return raw


def _decode_signature_bytes(sig_raw: bytes) -> bytes:
    if len(sig_raw) == 64:
        return sig_raw
    text = sig_raw.decode("ascii", errors="strict").strip()
    if len(text) == 128:
        try:
            decoded = bytes.fromhex(text)
            if len(decoded) == 64:
                return decoded
        except ValueError:
            pass
    try:
        decoded = base64.b64decode(text, validate=True)
    except Exception:
        raise RevocationVerificationError("malformed Ed25519 signature encoding") from None
    if len(decoded) != 64:
        raise RevocationVerificationError("Ed25519 signature must be 64 bytes")
    return decoded


def _verify_ed25519(public_key_bytes: bytes, message: bytes, signature: bytes) -> None:
    try:
        from nacl.exceptions import BadSignatureError
        from nacl.signing import VerifyKey

        vk = VerifyKey(public_key_bytes)
        try:
            vk.verify(message, signature)
            return
        except BadSignatureError:
            raise RevocationVerificationError("Ed25519 signature verification failed") from None
    except ImportError:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        pub = Ed25519PublicKey.from_public_bytes(public_key_bytes)
        try:
            pub.verify(signature, message)
        except InvalidSignature:
            raise RevocationVerificationError("Ed25519 signature verification failed") from None


def verify_revocation_payload(
    raw_json_bytes: bytes,
    raw_sig_bytes: bytes,
    *,
    cached_seq: int = 0,
    public_key_hex: str | None = None,
    now: datetime | None = None,
    environ=None,
) -> dict:
    """Verify Ed25519 signature, domain separation, schema_version, monotonic seq, and <=30d TTL."""
    if not isinstance(raw_json_bytes, (bytes, bytearray)) or len(raw_json_bytes) == 0:
        raise RevocationVerificationError("empty revocation payload")
    if len(raw_json_bytes) > MAX_REVOCATION_BYTES:
        raise RevocationVerificationError("revocation payload exceeds 64 KiB limit")
    if not isinstance(raw_sig_bytes, (bytes, bytearray)) or len(raw_sig_bytes) == 0:
        raise RevocationVerificationError("empty revocation signature")
    if len(raw_sig_bytes) > 1024:
        raise RevocationVerificationError("revocation signature exceeds size limit")

    env = os.environ if environ is None else environ
    key_hex = public_key_hex or env.get("AVALON_REVOCATION_PUBKEY_HEX") or DEFAULT_REVOCATION_PUBLIC_KEY_HEX
    pub_bytes = _decode_public_key_bytes(key_hex)
    sig_bytes = _decode_signature_bytes(bytes(raw_sig_bytes))

    try:
        payload = json.loads(bytes(raw_json_bytes).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RevocationVerificationError("revocation payload is not valid UTF-8 JSON") from None
    if not isinstance(payload, dict):
        raise RevocationVerificationError("revocation payload must be a JSON object")

    message = REVOCATION_DOMAIN_PREFIX + canonical_revocation_bytes(payload)
    _verify_ed25519(pub_bytes, message, sig_bytes)

    schema_version = payload.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        raise RevocationVerificationError("unsupported revocation schema_version (expected 1)")

    seq = payload.get("seq")
    if type(seq) is not int or seq < 1:
        raise RevocationVerificationError("revocation seq must be a positive integer")
    if type(cached_seq) is int and cached_seq > 0 and seq < cached_seq:
        raise RevocationVerificationError(
            f"revocation rollback rejected: received seq {seq} < cached seq {cached_seq}"
        )

    now_dt = _utc_now(now)
    try:
        issued_dt = _parse_iso_utc(payload.get("issued_at"), field_name="issued_at")
        expires_dt = _parse_iso_utc(payload.get("expires_at"), field_name="expires_at")
    except ValueError as exc:
        raise RevocationVerificationError(str(exc)) from None

    if issued_dt > now_dt + timedelta(seconds=MAX_FUTURE_SKEW_SECONDS):
        raise RevocationVerificationError("revocation issued_at is too far in the future")
    if expires_dt <= issued_dt:
        raise RevocationVerificationError("revocation expires_at must be after issued_at")
    if (expires_dt - issued_dt) > timedelta(days=MAX_REVOCATION_TTL_DAYS):
        raise RevocationVerificationError(
            f"revocation validity window exceeds {MAX_REVOCATION_TTL_DAYS} days"
        )
    if now_dt > expires_dt:
        raise RevocationVerificationError("revocation list is expired (anti-freeze check failed)")

    raw_revoked = payload.get("revoked", [])
    if not isinstance(raw_revoked, list):
        raise RevocationVerificationError("revocation 'revoked' field must be a list")
    revoked_map: dict[str, str] = {}
    for entry in raw_revoked:
        if isinstance(entry, str):
            pid = entry.strip()
            reason = "Revoked by maintainer advisory"
        elif isinstance(entry, dict):
            pid = str(entry.get("id") or "").strip()
            reason = str(entry.get("reason") or "Revoked by maintainer advisory").strip()[:240]
        else:
            raise RevocationVerificationError("invalid entry in revoked list")
        if not _PROVIDER_ID_RE.fullmatch(pid):
            raise RevocationVerificationError(f"invalid provider id in revoked list: {pid!r}")
        revoked_map[pid] = reason

    return {
        "schema_version": 1,
        "seq": seq,
        "issued_at": _format_iso(issued_dt),
        "expires_at": _format_iso(expires_dt),
        "revoked": revoked_map,
        "revoked_ids": sorted(revoked_map.keys()),
    }


def _allowed_revocation_hosts(environ=None, extra_hosts=None) -> frozenset[str]:
    env = os.environ if environ is None else environ
    hosts = set(REVOCATION_ALLOWED_HOSTS)
    raw_extras = []
    if extra_hosts:
        raw_extras.extend(extra_hosts)
    env_mirrors = str(env.get("AVALON_REVOCATION_MIRROR_HOSTS", "")).strip()
    if env_mirrors:
        raw_extras.extend(part.strip() for part in env_mirrors.split(",") if part.strip())
    for h in raw_extras:
        cleaned = str(h).strip().lower()
        if cleaned and _SAFE_HOSTNAME_RE.fullmatch(cleaned) and not local(cleaned):
            hosts.add(cleaned)
    return frozenset(hosts)


class _CaptureRedirectHandler(request.HTTPRedirectHandler):
    """Capture 3xx redirect Location instead of following it automatically."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise _RedirectCaptured(code, newurl)


class _RedirectCaptured(Exception):
    def __init__(self, code: int, location: str):
        super().__init__(location)
        self.code = code
        self.location = location


def fetch_allowlisted_https(
    url: str,
    *,
    allowed_hosts: frozenset[str] = REVOCATION_ALLOWED_HOSTS,
    max_redirects: int = MAX_REVOCATION_REDIRECTS,
    max_bytes: int = MAX_REVOCATION_BYTES,
    timeout: float = REVOCATION_FETCH_TIMEOUT_SECONDS,
    allow_private: bool = False,
    ssl_context=None,
    opener_factory=None,
) -> bytes:
    """Fetch an HTTPS resource with <=2 allowlisted HTTPS redirects, DNS SSRF pinning, 64 KiB cap, 8s timeout."""
    current_url = url
    hops = 0
    while True:
        parsed = parse.urlsplit(current_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise RevocationVerificationError("revocation URL must use HTTPS without credentials")
        host_lower = parsed.hostname.lower()
        if host_lower not in allowed_hosts:
            raise RevocationVerificationError(f"revocation host not in allowlist: {host_lower}")

        if opener_factory is not None:
            opener = opener_factory(allow_private=allow_private, ssl_context=ssl_context)
        else:
            opener = request.build_opener(
                request.ProxyHandler({}),
                _CaptureRedirectHandler(),
                PinnedHTTPSHandler(allow_private=allow_private, context=ssl_context),
            )
        req = request.Request(
            current_url,
            headers={
                "Accept": "application/json, application/octet-stream",
                "User-Agent": "RelayDesk-RevocationVerifier/1",
            },
            method="GET",
        )
        try:
            with closing(opener.open(req, timeout=timeout)) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise RevocationVerificationError(f"revocation response exceeds {max_bytes} byte limit")
                return raw
        except _RedirectCaptured as redir:
            if hops >= max_redirects:
                raise RevocationVerificationError(f"revocation fetch exceeded max {max_redirects} redirects") from None
            next_url = parse.urljoin(current_url, redir.location)
            current_url = next_url
            hops += 1
            continue
        except SSRFBlockedError as exc:
            raise RevocationVerificationError(str(exc)) from None
        except error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code in {301, 302, 303, 307, 308}:
                loc = exc.headers.get("Location") if exc.headers else None
                if not loc:
                    raise RevocationVerificationError("redirect missing Location header") from None
                if hops >= max_redirects:
                    raise RevocationVerificationError(
                        f"revocation fetch exceeded max {max_redirects} redirects"
                    ) from None
                current_url = parse.urljoin(current_url, loc)
                hops += 1
                continue
            raise RevocationNetworkError(f"HTTP {code}") from None
        except (error.URLError, HTTPException, OSError, TimeoutError) as exc:
            raise RevocationNetworkError(str(exc)) from None


def verify_and_update_revocations(
    state_dir,
    *,
    revocations_url: str | None = None,
    signature_url: str | None = None,
    public_key_hex: str | None = None,
    extra_allowed_hosts=None,
    allow_private: bool = False,
    ssl_context=None,
    opener_factory=None,
    now: datetime | None = None,
    environ=None,
) -> dict:
    """Actively fetch and verify the Ed25519-signed revocation list and persist to .relay/gateway-revocations.json."""
    env = os.environ if environ is None else environ
    now_dt = _utc_now(now)
    checked_at = _format_iso(now_dt)
    cached = load_cached_revocations(state_dir)
    cached_seq = cached["seq"]
    cached_revoked = dict(cached["revoked"])
    cached_expires = cached["expires_at"]

    target_url = (revocations_url or env.get("AVALON_REVOCATION_URL") or DEFAULT_REVOCATION_URL).strip()
    sig_url = (signature_url or (target_url + ".sig")).strip()
    allowed_hosts = _allowed_revocation_hosts(environ=env, extra_hosts=extra_allowed_hosts)

    try:
        if not target_url:
            raise RevocationVerificationError("No revocation URL configured — status unverified")
        json_bytes = fetch_allowlisted_https(
            target_url,
            allowed_hosts=allowed_hosts,
            allow_private=allow_private,
            ssl_context=ssl_context,
            opener_factory=opener_factory,
        )
        sig_bytes = fetch_allowlisted_https(
            sig_url,
            allowed_hosts=allowed_hosts,
            allow_private=allow_private,
            ssl_context=ssl_context,
            opener_factory=opener_factory,
        )
    except RevocationNetworkError:
        err_msg = NETWORK_UNREACHABLE_ERROR
        persisted = {
            "verified": False,
            "seq": cached_seq,
            "checked_at": checked_at,
            "expires_at": cached_expires,
            "error": err_msg,
            "revoked": cached_revoked,
        }
        save_cached_revocations(state_dir, persisted)
        return {
            "ok": False,
            "verified": False,
            "seq": cached_seq,
            "revoked_ids": sorted(cached_revoked.keys()),
            "checked_at": checked_at,
            "expires_at": cached_expires,
            "error": err_msg,
        }
    except RevocationVerificationError as exc:
        err_msg = str(exc)
        persisted = {
            "verified": False,
            "seq": cached_seq,
            "checked_at": checked_at,
            "expires_at": cached_expires,
            "error": err_msg,
            "revoked": cached_revoked,
        }
        save_cached_revocations(state_dir, persisted)
        return {
            "ok": False,
            "verified": False,
            "seq": cached_seq,
            "revoked_ids": sorted(cached_revoked.keys()),
            "checked_at": checked_at,
            "expires_at": cached_expires,
            "error": err_msg,
        }

    try:
        verified = verify_revocation_payload(
            json_bytes,
            sig_bytes,
            cached_seq=cached_seq,
            public_key_hex=public_key_hex,
            now=now_dt,
            environ=env,
        )
    except RevocationVerificationError as exc:
        err_msg = str(exc)
        persisted = {
            "verified": False,
            "seq": cached_seq,
            "checked_at": checked_at,
            "expires_at": cached_expires,
            "error": err_msg,
            "revoked": cached_revoked,
        }
        save_cached_revocations(state_dir, persisted)
        return {
            "ok": False,
            "verified": False,
            "seq": cached_seq,
            "revoked_ids": sorted(cached_revoked.keys()),
            "checked_at": checked_at,
            "expires_at": cached_expires,
            "error": err_msg,
        }

    persisted = {
        "verified": True,
        "seq": verified["seq"],
        "checked_at": checked_at,
        "expires_at": verified["expires_at"],
        "error": None,
        "revoked": verified["revoked"],
    }
    save_cached_revocations(state_dir, persisted)
    return {
        "ok": True,
        "verified": True,
        "seq": verified["seq"],
        "revoked_ids": verified["revoked_ids"],
        "checked_at": checked_at,
        "expires_at": verified["expires_at"],
        "error": None,
    }


def _validate_catalog_entry(entry: dict, *, generated_dt: datetime, now_dt: datetime, revoked_map: dict) -> dict:
    if not isinstance(entry, dict):
        raise ValueError("provider catalog entry must be an object")
    pid = str(entry.get("id") or "").strip()
    if not _PROVIDER_ID_RE.fullmatch(pid):
        raise ValueError(f"invalid provider id: {pid!r}")
    name = str(entry.get("name") or "").strip()
    if not name:
        raise ValueError(f"provider {pid} missing name")
    tier = str(entry.get("tier") or "").strip()
    if tier not in VALID_TIERS:
        raise ValueError(f"provider {pid} invalid tier: {tier!r}")
    sponsored = entry.get("sponsored", False)
    if not isinstance(sponsored, bool):
        raise ValueError(f"provider {pid} sponsored must be boolean")

    direct_url = _validate_https_public_url(entry.get("direct_url"), label=f"{pid}.direct_url")
    base_url = _validate_https_public_url(entry.get("base_url"), label=f"{pid}.base_url").rstrip("/")
    raw_aff = entry.get("affiliate_url")
    affiliate_url = _validate_https_public_url(raw_aff, label=f"{pid}.affiliate_url") if raw_aff is not None else None
    if not sponsored and affiliate_url is not None:
        raise ValueError(f"non-sponsored provider {pid} cannot carry affiliate_url")

    api_format = str(entry.get("api_format") or "").strip()
    if api_format not in VALID_API_FORMATS:
        raise ValueError(f"provider {pid} invalid api_format: {api_format!r}")
    env_var = str(entry.get("env_var") or "").strip()
    if not ENV.fullmatch(env_var):
        raise ValueError(f"provider {pid} invalid env_var: {env_var!r}")

    rec_privacy = str(entry.get("recommended_privacy_mode") or "redact").strip()
    if rec_privacy not in VALID_PRIVACY_MODES:
        raise ValueError(f"provider {pid} invalid recommended_privacy_mode: {rec_privacy!r}")
    if (tier == "class_b" or sponsored) and rec_privacy not in {"redact", "block"}:
        raise ValueError(f"provider {pid} (class_b/sponsored) must recommend 'redact' or 'block'")

    raw_exp = entry.get("expires_at")
    expires_at_str = None
    expired = False
    if raw_exp is not None:
        exp_dt = _parse_iso_utc(raw_exp, field_name=f"{pid}.expires_at")
        if sponsored and (exp_dt - generated_dt) > timedelta(days=MAX_CATALOG_SPONSOR_TTL_DAYS):
            exp_dt = generated_dt + timedelta(days=MAX_CATALOG_SPONSOR_TTL_DAYS)
        expires_at_str = _format_iso(exp_dt)
        expired = now_dt > exp_dt
    elif sponsored:
        # Fail-safe: any sponsored entry missing expires_at is treated as expired!
        expired = True

    revoked = pid in revoked_map
    revoke_reason = revoked_map.get(pid) if revoked else None

    # Automatically collapse affiliate URL when expired or revoked.
    effective_affiliate = None if (expired or revoked) else affiliate_url

    return {
        "id": pid,
        "name": name,
        "tier": tier,
        "sponsored": sponsored,
        "affiliate_url": effective_affiliate,
        "direct_url": direct_url,
        "base_url": base_url,
        "api_format": api_format,
        "env_var": env_var,
        "disclosure_en": str(entry.get("disclosure_en") or ""),
        "disclosure_zh": str(entry.get("disclosure_zh") or ""),
        "zdr_note_en": str(entry.get("zdr_note_en") or ""),
        "zdr_note_zh": str(entry.get("zdr_note_zh") or ""),
        "recommended_privacy_mode": rec_privacy,
        "expires_at": expires_at_str,
        "expired": expired,
        "revoked": revoked,
        "revoke_reason": revoke_reason,
    }


def load_provider_catalog(
    state_dir,
    *,
    catalog_path: Path | None = None,
    now: datetime | None = None,
    environ=None,
) -> dict:
    """Return the curated provider directory aligned with the cross-team GET /api/gateway/providers contract."""
    env = os.environ if environ is None else environ
    now_dt = _utc_now(now)
    src_path = Path(catalog_path) if catalog_path is not None else CATALOG_PATH
    raw_doc = json.loads(src_path.read_text(encoding="utf-8"))
    if not isinstance(raw_doc, dict) or not isinstance(raw_doc.get("providers"), list):
        raise ValueError("invalid provider_catalog.json structure")

    catalog_version = str(raw_doc.get("catalog_version") or "unknown")
    generated_at_raw = str(raw_doc.get("generated_at") or _format_iso(now_dt))
    generated_dt = _parse_iso_utc(generated_at_raw, field_name="generated_at")

    clean_env = is_clean_mode_env(env)
    prefs = load_gateway_prefs(state_dir)
    hide_sponsors = clean_env or bool(prefs.get("hide_sponsors", False))

    rev_state = load_cached_revocations(state_dir)
    rev_verified = bool(rev_state["verified"])
    rev_error = rev_state["error"]
    if rev_verified and rev_state["expires_at"]:
        try:
            rev_exp_dt = _parse_iso_utc(rev_state["expires_at"], field_name="revocation.expires_at")
            if now_dt > rev_exp_dt:
                rev_verified = False
                rev_error = "Cached revocation list expired — please re-verify"
        except ValueError:
            rev_verified = False
            rev_error = "Cached revocation expiry timestamp invalid"

    revoked_map = rev_state["revoked"]
    providers = []
    for raw_entry in raw_doc["providers"]:
        item = _validate_catalog_entry(
            raw_entry,
            generated_dt=generated_dt,
            now_dt=now_dt,
            revoked_map=revoked_map,
        )
        if hide_sponsors and item["sponsored"]:
            continue
        if hide_sponsors:
            item["affiliate_url"] = None
        providers.append(item)

    return {
        "hide_sponsors": hide_sponsors,
        "clean_mode_env": clean_env,
        "catalog_version": catalog_version,
        "generated_at": _format_iso(generated_dt),
        "providers": providers,
        "revocation_status": {
            "verified": rev_verified,
            "seq": int(rev_state["seq"]),
            "checked_at": rev_state["checked_at"],
            "expires_at": rev_state["expires_at"],
            "error": rev_error,
        },
    }
