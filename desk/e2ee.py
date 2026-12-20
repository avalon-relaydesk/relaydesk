"""End-to-End Encryption (E2EE) primitives for Avalon Rendezvous & Blind Relay.

Built strictly on `cryptography` (zero PyNaCl dependency so every Avalon venv
and standalone Docker image shares identical crypto behavior without touching
`desk/binding_proof.py`):
- Persistent Ed25519 node identity key (`<state>/node_federation.key`, 64-char
  raw hex, 0o600 via `ensure_private_dir` & `ensure_private_file_permissions`).
- Ephemeral X25519 ECDH keypair signed by Ed25519 over canonical JSON
  `(x25519_pub, node_id, room_code, expires_at)` to prevent relay MITM.
- HKDF-SHA256 directional key derivation (`salt = sha256(sorted(ed25519_a, ed25519_b) || room_code)`,
  `info = b"avalon-e2ee-v1"`) yielding distinct 32-byte `(tx_key, rx_key)` per direction.
- Deterministic emoji-free SAS visual fingerprint:
  `SHA-256(b"avalon-sas-v1" || sorted_ed25519_pubs || sorted_x25519_pubs)` -> `482-917 · A7F2-9C41`.
- AEAD encrypt/decrypt supporting `chacha20-poly1305` (default) & `aes-256-gcm`
  with 96-bit random nonce, canonical AAD binding `(from_node, to_node, msg_id, seq, cipher)`,
  and replay defense (seen `msg_id` + monotonic `seq` tracking).
"""
from __future__ import annotations

import base64
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading
import time
from typing import Any, Final

from .fs_compat import atomic_replace, ensure_private_dir, ensure_private_file_permissions

try:
    from cryptography.exceptions import InvalidSignature, InvalidTag
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
        X25519PublicKey,
    )
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    _HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover - guarded fallback
    InvalidSignature = Exception  # type: ignore[assignment]
    InvalidTag = Exception  # type: ignore[assignment]
    Ed25519PrivateKey = None  # type: ignore[assignment]
    Ed25519PublicKey = None  # type: ignore[assignment]
    X25519PrivateKey = None  # type: ignore[assignment]
    X25519PublicKey = None  # type: ignore[assignment]
    AESGCM = None  # type: ignore[assignment]
    ChaCha20Poly1305 = None  # type: ignore[assignment]
    HKDF = None  # type: ignore[assignment]
    hashes = None  # type: ignore[assignment]
    serialization = None  # type: ignore[assignment]
    _HAS_CRYPTOGRAPHY = False


NODE_IDENTITY_KEY_NAME = "node_federation.key"
E2EE_SESSIONS_FILE = "e2ee-sessions.json"

HKDF_INFO = b"avalon-e2ee-v1"
SAS_PREFIX = b"avalon-sas-v1"
# Public, fixed protocol identifiers shared by all peers.
REQUEST_AUTH_DOMAIN: Final[str] = "avalon-rendezvous-v1"
REQUEST_AUTH_DOMAIN_V2: Final[str] = "avalon-rendezvous-v2"
REPLAY_WINDOW_BITS = 64
_REPLAY_WINDOW_MASK = (1 << REPLAY_WINDOW_BITS) - 1
_REQUEST_NONCE_RE = re.compile(r"^[A-Za-z0-9._-]{8,128}$")

DEFAULT_CIPHER = "chacha20-poly1305"
SUPPORTED_CIPHERS = frozenset({"chacha20-poly1305", "aes-256-gcm"})
NONCE_BYTES = 12
KEY_BYTES = 32
ENVELOPE_VERSION = 1

ROOM_CODE_ALPHABET_8CHAR = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
ROOM_CODE_FORMATS = frozenset({"6digit", "8char"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX128_RE = re.compile(r"^[0-9a-f]{128}$")
_CODE_6DIGIT_RE = re.compile(r"^[0-9]{6}$")
_CODE_8CHAR_RE = re.compile(r"^[23456789ABCDEFGHJKLMNPQRSTUVWXYZ]{8}$")

# Known small-order Curve25519 public points (RFC 7748 Section 6.1) to reject early.
_LOW_ORDER_X25519_POINTS = frozenset({
    bytes(32),
    bytes([1]) + bytes(31),
    bytes.fromhex("e0eb7a7c3b41b8ae1656e3faf19fc46ada098deb9c32b1fd866205165f49b800"),
    bytes.fromhex("5f9c95bca3508c24b1d0b1559c83ef5b04445cc4581c8e86d8224eddd09f1157"),
    bytes.fromhex("ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
    bytes.fromhex("edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
    bytes.fromhex("eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
    bytes.fromhex("ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"),
    bytes.fromhex("edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"),
    bytes.fromhex("eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"),
})

MAX_REQUEST_CLOCK_SKEW_SECONDS = 120.0
DEFAULT_REPLAY_MAX_IDS = 4096


class E2EEError(ValueError):
    """Base error for Avalon E2EE cryptographic operations."""


class SignatureError(E2EEError):
    """Raised when an Ed25519 signature check fails."""


class DecryptionError(E2EEError):
    """Raised when AEAD authentication or envelope decoding fails."""


class ReplayError(E2EEError):
    """Raised when a duplicate msg_id or non-monotonic seq is replayed."""


def crypto_available() -> bool:
    return _HAS_CRYPTOGRAPHY


def require_crypto() -> None:
    if not _HAS_CRYPTOGRAPHY:
        raise E2EEError("cryptography library is required for Avalon E2EE")


# ---------------------------------------------------------------------------
# Pairing Room Code Helpers (6-digit numeric & 8-char unambiguous Base32-like)
# ---------------------------------------------------------------------------

def normalize_room_code(raw: str) -> str:
    """Normalize a user-entered room code (strip spaces/hyphens, uppercase)."""
    if not isinstance(raw, str):
        raise E2EEError("room_code must be a string")
    cleaned = re.sub(r"[\s\-]+", "", raw.strip()).upper()
    if not cleaned:
        raise E2EEError("room_code cannot be empty")
    return cleaned


def detect_room_code_format(code: str) -> str | None:
    cleaned = re.sub(r"[\s\-]+", "", str(code or "").strip()).upper()
    if _CODE_6DIGIT_RE.fullmatch(cleaned):
        return "6digit"
    if _CODE_8CHAR_RE.fullmatch(cleaned):
        return "8char"
    return None


def is_valid_room_code(code: str, *, code_format: str | None = None) -> bool:
    detected = detect_room_code_format(code)
    if detected is None:
        return False
    if code_format is not None and detected != code_format:
        return False
    return True


def generate_room_code(code_format: str = "6digit") -> str:
    """Generate a CSPRNG pairing room code (`6digit` or `8char`)."""
    fmt = str(code_format or "6digit").strip().lower()
    if fmt == "6digit":
        return f"{secrets.randbelow(1_000_000):06d}"
    if fmt == "8char":
        return "".join(secrets.choice(ROOM_CODE_ALPHABET_8CHAR) for _ in range(8))
    raise E2EEError(f"unsupported code_format: {code_format!r}")


# ---------------------------------------------------------------------------
# Persistent Ed25519 Node Identity Key (`<state>/node_federation.key`)
# ---------------------------------------------------------------------------

def _replace_with_retry(src: str | Path, dst: Path, *, attempts: int = 12) -> None:
    atomic_replace(src, dst, retries=attempts)


def _atomic_write_private_bytes(path: Path, raw: bytes) -> None:
    ensure_private_dir(path.parent, parents=True, exist_ok=True)
    if path.is_symlink():
        raise E2EEError(f"refusing to write through symlink: {path}")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".e2ee-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        ensure_private_file_permissions(tmp_name, 0o600)
        _replace_with_retry(tmp_name, path)
        ensure_private_file_permissions(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_private_hex_key(path: Path) -> bytes:
    if path.is_symlink():
        raise E2EEError("node identity key cannot be a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise E2EEError("node identity key must be an exclusive regular file")
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            ensure_private_file_permissions(path, 0o600)
            info = os.fstat(source.fileno())
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise E2EEError("node identity key must have 0600 permissions owned by current user")
        raw = source.read(128).strip()
    try:
        text = raw.decode("ascii").lower()
    except UnicodeDecodeError as exc:
        raise E2EEError("invalid node identity key encoding") from exc
    if not _HEX64_RE.fullmatch(text):
        raise E2EEError("invalid Ed25519 private key format (expected 64 lowercase hex chars)")
    return bytes.fromhex(text)


def load_or_create_identity_key(
    state_dir: str | Path,
    *,
    key_name: str = NODE_IDENTITY_KEY_NAME,
    create: bool = True,
) -> Ed25519PrivateKey:
    """Load or atomically create `<state>/node_federation.key` (64-char raw hex, 0o600)."""
    require_crypto()
    state = Path(state_dir)
    path = state / key_name
    if path.is_symlink():
        raise E2EEError("node identity key cannot be a symlink")
    if not path.exists():
        if not create:
            raise FileNotFoundError(f"node identity key not found: {path}")
        ensure_private_dir(state, parents=True, exist_ok=True)
        new_key = Ed25519PrivateKey.generate()
        raw = new_key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        # Exact 64 lowercase hex bytes (no trailing newline) for compatibility with binding_proof.py.
        payload = raw.hex().encode("ascii")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                ensure_private_file_permissions(path, 0o600)
            except BaseException:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        except FileExistsError:
            pass
    key_bytes = _read_private_hex_key(path)
    return Ed25519PrivateKey.from_private_bytes(key_bytes)


def identity_public_hex(private_key: Ed25519PrivateKey) -> str:
    """Return 64-char lowercase hex representation of an Ed25519 public key."""
    require_crypto()
    raw = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return raw.hex()


def identity_private_hex(private_key: Ed25519PrivateKey) -> str:
    """Return 64-char lowercase hex representation of an Ed25519 private key."""
    require_crypto()
    raw = private_key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    return raw.hex()


def validate_ed25519_pub_hex(pub_hex: Any) -> bytes:
    """Validate and decode a 64-char hex Ed25519 public key using `cryptography`."""
    require_crypto()
    if not isinstance(pub_hex, str):
        raise E2EEError("ed25519_pub must be a hex string")
    norm = pub_hex.strip().lower()
    if not _HEX64_RE.fullmatch(norm):
        raise E2EEError("ed25519_pub must be 64 lowercase hex characters")
    raw = bytes.fromhex(norm)
    try:
        Ed25519PublicKey.from_public_bytes(raw)
    except ValueError as exc:
        raise E2EEError("invalid Ed25519 public key bytes") from exc
    return raw


def validate_x25519_pub_hex(pub_hex: Any) -> bytes:
    """Validate and decode a 64-char hex X25519 public key, rejecting low-order points."""
    require_crypto()
    if not isinstance(pub_hex, str):
        raise E2EEError("x25519_pub must be a hex string")
    norm = pub_hex.strip().lower()
    if not _HEX64_RE.fullmatch(norm):
        raise E2EEError("x25519_pub must be 64 lowercase hex characters")
    raw = bytes.fromhex(norm)
    if raw in _LOW_ORDER_X25519_POINTS:
        raise E2EEError("rejected low-order X25519 public key")
    try:
        X25519PublicKey.from_public_bytes(raw)
    except ValueError as exc:
        raise E2EEError("invalid X25519 public key bytes") from exc
    return raw


def sign_bytes(private_key: Ed25519PrivateKey, data: bytes) -> str:
    """Sign raw bytes with Ed25519, returning 128-char lowercase hex."""
    require_crypto()
    return private_key.sign(data).hex()


def verify_signature(pub_hex: str, signature_hex: str, data: bytes) -> bool:
    """Verify an Ed25519 signature over `data` using strictly `cryptography`."""
    require_crypto()
    if not isinstance(signature_hex, str):
        return False
    sig_norm = signature_hex.strip().lower()
    if not _HEX128_RE.fullmatch(sig_norm):
        return False
    try:
        pub_bytes = validate_ed25519_pub_hex(pub_hex)
        Ed25519PublicKey.from_public_bytes(pub_bytes).verify(bytes.fromhex(sig_norm), data)
        return True
    except (E2EEError, ValueError, InvalidSignature):
        return False


# ---------------------------------------------------------------------------
# Ephemeral X25519 ECDH Key Offer Signed by Ed25519 (MITM Defense)
# ---------------------------------------------------------------------------

def generate_ephemeral_x25519() -> tuple[X25519PrivateKey, str]:
    """Generate an ephemeral X25519 keypair, returning `(private_key, pub_hex)`."""
    require_crypto()
    priv = X25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return priv, pub_raw.hex()


def x25519_private_hex(private_key: X25519PrivateKey) -> str:
    require_crypto()
    return private_key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    ).hex()


def x25519_from_private_hex(priv_hex: str) -> X25519PrivateKey:
    require_crypto()
    norm = str(priv_hex or "").strip().lower()
    if not _HEX64_RE.fullmatch(norm):
        raise E2EEError("invalid X25519 private key hex")
    return X25519PrivateKey.from_private_bytes(bytes.fromhex(norm))


def parse_expires_at(value: int | float | str) -> float:
    """Parse an integer/float unix epoch or ISO-8601 UTC timestamp into unix epoch seconds."""
    if isinstance(value, bool):
        raise E2EEError("expires_at cannot be boolean")
    if isinstance(value, (int, float)):
        val = float(value)
        if not math.isfinite(val) or val <= 0:
            raise E2EEError("expires_at epoch must be finite and positive")
        return val
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            val = float(text)
        except ValueError:
            val = None
        if val is not None:
            if not math.isfinite(val) or val <= 0:
                raise E2EEError("expires_at epoch must be finite and positive")
            return val
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
        except ValueError as exc:
            raise E2EEError(f"invalid expires_at timestamp: {value!r}") from exc
        if not math.isfinite(ts) or ts <= 0:
            raise E2EEError("expires_at epoch must be finite and positive")
        return ts
    raise E2EEError("expires_at is required")


def key_offer_signing_bytes(
    *,
    x25519_pub: str,
    node_id: str,
    room_code: str,
    expires_at: int | float | str,
) -> bytes:
    """Canonical JSON bytes over `(x25519_pub, node_id, room_code, expires_at)`."""
    validate_x25519_pub_hex(x25519_pub)
    if not isinstance(node_id, str) or not node_id.strip():
        raise E2EEError("node_id must be a non-empty string")
    if not isinstance(room_code, str):
        raise E2EEError("room_code must be a string")
    parse_expires_at(expires_at)
    payload = {
        "x25519_pub": x25519_pub.strip().lower(),
        "node_id": node_id.strip(),
        "room_code": room_code.strip().upper(),
        "expires_at": expires_at,
    }
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def create_signed_key_offer(
    ed25519_priv: Ed25519PrivateKey,
    *,
    node_id: str,
    room_code: str,
    expires_at: int | float | str,
    x25519_priv: X25519PrivateKey | None = None,
) -> tuple[X25519PrivateKey, dict[str, Any]]:
    """Generate (or reuse) an ephemeral X25519 keypair and sign it with persistent Ed25519."""
    require_crypto()
    if x25519_priv is None:
        eph_priv, x25519_pub = generate_ephemeral_x25519()
    else:
        eph_priv = x25519_priv
        x25519_pub = eph_priv.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        ).hex()
    norm_code = room_code.strip().upper()
    norm_node = node_id.strip()
    ed_pub = identity_public_hex(ed25519_priv)
    msg = key_offer_signing_bytes(
        x25519_pub=x25519_pub,
        node_id=norm_node,
        room_code=norm_code,
        expires_at=expires_at,
    )
    signature = sign_bytes(ed25519_priv, msg)
    offer = {
        "node_id": norm_node,
        "room_code": norm_code,
        "ed25519_pub": ed_pub,
        "x25519_pub": x25519_pub,
        "expires_at": expires_at,
        "signature": signature,
    }
    return eph_priv, offer


def verify_signed_key_offer(
    offer: dict[str, Any],
    *,
    expected_room_code: str | None = None,
    expected_node_id: str | None = None,
    expected_ed25519_pub: str | None = None,
    now: float | None = None,
    check_expiry: bool = True,
) -> dict[str, Any]:
    """Verify an Ed25519-signed ephemeral X25519 key offer to block relay MITM."""
    require_crypto()
    if not isinstance(offer, dict):
        raise SignatureError("signed key offer must be a JSON object")
    node_id = str(offer.get("node_id") or "").strip()
    room_code = str(offer.get("room_code") or "").strip().upper()
    ed25519_pub = str(offer.get("ed25519_pub") or "").strip().lower()
    x25519_pub = str(offer.get("x25519_pub") or "").strip().lower()
    expires_at = offer.get("expires_at")
    signature = str(offer.get("signature") or "").strip().lower()

    if not node_id:
        raise SignatureError("missing node_id in key offer")
    validate_ed25519_pub_hex(ed25519_pub)
    validate_x25519_pub_hex(x25519_pub)
    exp_epoch = parse_expires_at(expires_at)

    if expected_room_code is not None and room_code != expected_room_code.strip().upper():
        raise SignatureError("key offer room_code mismatch")
    if expected_node_id is not None and node_id != expected_node_id.strip():
        raise SignatureError("key offer node_id mismatch")
    if expected_ed25519_pub is not None and ed25519_pub != expected_ed25519_pub.strip().lower():
        raise SignatureError("key offer ed25519_pub mismatch")
    if check_expiry:
        current = time.time() if now is None else float(now)
        if not math.isfinite(current):
            raise SignatureError("invalid current timestamp")
        if exp_epoch <= current:
            raise SignatureError("key offer has expired")

    msg = key_offer_signing_bytes(
        x25519_pub=x25519_pub,
        node_id=node_id,
        room_code=room_code,
        expires_at=expires_at,
    )
    if not verify_signature(ed25519_pub, signature, msg):
        raise SignatureError("Ed25519 signature verification failed for X25519 key offer")

    return {
        "node_id": node_id,
        "room_code": room_code,
        "ed25519_pub": ed25519_pub,
        "x25519_pub": x25519_pub,
        "expires_at": expires_at,
        "expires_epoch": exp_epoch,
        "signature": signature,
    }


# ---------------------------------------------------------------------------
# Directional HKDF-SHA256 Session Key Derivation & Emoji-Free SAS Fingerprint
# ---------------------------------------------------------------------------

def derive_directional_keys(
    my_x25519_priv: X25519PrivateKey,
    peer_x25519_pub_hex: str,
    *,
    my_ed25519_pub_hex: str,
    peer_ed25519_pub_hex: str,
    room_code: str,
) -> tuple[bytes, bytes]:
    """Derive directional 32-byte `(tx_key, rx_key)` via X25519 ECDH + HKDF-SHA256.

    `salt = sha256(sorted(ed25519_a, ed25519_b) || room_code)`
    `info = b"avalon-e2ee-v1"`
    Returns `(tx_key, rx_key)` such that `A.tx_key == B.rx_key`, `A.rx_key == B.tx_key`,
    and `tx_key != rx_key`.
    """
    require_crypto()
    my_ed = validate_ed25519_pub_hex(my_ed25519_pub_hex)
    peer_ed = validate_ed25519_pub_hex(peer_ed25519_pub_hex)
    if my_ed == peer_ed:
        raise E2EEError("cannot derive session keys with identical local and peer identity keys")
    peer_x_bytes = validate_x25519_pub_hex(peer_x25519_pub_hex)
    norm_code = str(room_code or "").strip().upper()
    if not norm_code:
        raise E2EEError("room_code is required for HKDF salt")

    shared_secret = my_x25519_priv.exchange(X25519PublicKey.from_public_bytes(peer_x_bytes))
    if hmac.compare_digest(shared_secret, bytes(32)):
        raise E2EEError("X25519 shared secret is all-zero (low-order peer key)")

    low_ed, high_ed = (my_ed, peer_ed) if my_ed < peer_ed else (peer_ed, my_ed)
    salt = hashlib.sha256(low_ed + high_ed + norm_code.encode("utf-8")).digest()
    material = HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_BYTES * 2,
        salt=salt,
        info=HKDF_INFO,
    ).derive(shared_secret)
    low_to_high = material[:KEY_BYTES]
    high_to_low = material[KEY_BYTES:]
    if my_ed == low_ed:
        return low_to_high, high_to_low
    return high_to_low, low_to_high


def compute_sas_fingerprint(
    ed25519_pub_a: str,
    ed25519_pub_b: str,
    x25519_pub_a: str,
    x25519_pub_b: str,
) -> str:
    """Compute deterministic emoji-free SAS visual fingerprint (`482-917 · A7F2-9C41`).

    `SHA-256(b"avalon-sas-v1" || sorted_ed25519_pubs || sorted_x25519_pubs)`
    Order-independent across peer A and peer B.
    """
    ed_a = validate_ed25519_pub_hex(ed25519_pub_a)
    ed_b = validate_ed25519_pub_hex(ed25519_pub_b)
    x_a = validate_x25519_pub_hex(x25519_pub_a)
    x_b = validate_x25519_pub_hex(x25519_pub_b)

    sorted_ed = b"".join(sorted((ed_a, ed_b)))
    sorted_x = b"".join(sorted((x_a, x_b)))
    digest = hashlib.sha256(SAS_PREFIX + sorted_ed + sorted_x).digest()

    num = int.from_bytes(digest[:4], "big") % 1_000_000
    digits = f"{num:06d}"
    hex_tag = digest[4:8].hex().upper()
    return f"{digits[:3]}-{digits[3:]} · {hex_tag[:4]}-{hex_tag[4:]}"


# ---------------------------------------------------------------------------
# AEAD Encrypt / Decrypt + Replay Defense
# ---------------------------------------------------------------------------

def _aead_aad(from_node: str, to_node: str, msg_id: str, seq: int, cipher: str) -> bytes:
    return json.dumps(
        {
            "cipher": cipher,
            "from_node": from_node,
            "msg_id": msg_id,
            "seq": seq,
            "to_node": to_node,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _make_aead(key: bytes, cipher: str):
    require_crypto()
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        raise E2EEError("AEAD key must be exactly 32 bytes")
    if cipher == "chacha20-poly1305":
        return ChaCha20Poly1305(bytes(key))
    if cipher == "aes-256-gcm":
        return AESGCM(bytes(key))
    raise E2EEError(f"unsupported AEAD cipher: {cipher!r}")


def _merge_rx_window(hi_a: int, bm_a: int, hi_b: int, bm_b: int) -> tuple[int, int]:
    """Merge two 64-bit sliding replay windows monotonically without losing seen bits."""
    hi_a = max(0, int(hi_a))
    hi_b = max(0, int(hi_b))
    bm_a = int(bm_a) & _REPLAY_WINDOW_MASK
    bm_b = int(bm_b) & _REPLAY_WINDOW_MASK
    if hi_a <= 0:
        return hi_b, bm_b
    if hi_b <= 0:
        return hi_a, bm_a
    if hi_a >= hi_b:
        shift = hi_a - hi_b
        shifted_b = (bm_b << shift) & _REPLAY_WINDOW_MASK if shift < REPLAY_WINDOW_BITS else 0
        return hi_a, (bm_a | shifted_b) & _REPLAY_WINDOW_MASK
    shift = hi_b - hi_a
    shifted_a = (bm_a << shift) & _REPLAY_WINDOW_MASK if shift < REPLAY_WINDOW_BITS else 0
    return hi_b, (bm_b | shifted_a) & _REPLAY_WINDOW_MASK


class ReplayGuard:
    """Thread-safe RFC-6479 style 64-bit sliding-window replay defense per sender."""

    def __init__(self, *, max_seen_per_peer: int = DEFAULT_REPLAY_MAX_IDS) -> None:
        self._max_seen = max(64, int(max_seen_per_peer))
        self._lock = threading.Lock()
        self._highest_seq: dict[str, int] = {}
        self._window_bitmap: dict[str, int] = {}
        self._seen_order: dict[str, deque[str]] = {}
        self._seen_set: dict[str, set[str]] = {}

    def set_peer_cursor(
        self,
        peer_node_id: str,
        highest_seq: int,
        *,
        window_bitmap: int | None = None,
    ) -> None:
        hi = int(highest_seq)
        if hi <= 0:
            return
        if window_bitmap is None:
            # Conservative default for legacy files without persisted bitmap:
            # mark all prior sequence numbers up to highest_seq as already seen.
            bm = ((1 << min(hi, REPLAY_WINDOW_BITS)) - 1) & _REPLAY_WINDOW_MASK
        else:
            bm = (int(window_bitmap) | 1) & _REPLAY_WINDOW_MASK
        with self._lock:
            cur_hi = self._highest_seq.get(peer_node_id, 0)
            cur_bm = self._window_bitmap.get(peer_node_id, 0)
            merged_hi, merged_bm = _merge_rx_window(cur_hi, cur_bm, hi, bm)
            self._highest_seq[peer_node_id] = merged_hi
            self._window_bitmap[peer_node_id] = merged_bm

    def highest_seq(self, peer_node_id: str) -> int:
        with self._lock:
            return self._highest_seq.get(peer_node_id, 0)

    def window_bitmap(self, peer_node_id: str) -> int:
        with self._lock:
            return self._window_bitmap.get(peer_node_id, 0)

    def check_and_record(self, from_node: str, msg_id: str, seq: int) -> None:
        """Atomically reject duplicate `msg_id`, replayed `seq`, or out-of-window `seq`, else record it."""
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            raise ReplayError("seq must be a positive integer")
        if not isinstance(msg_id, str) or not msg_id.strip():
            raise ReplayError("msg_id must be a non-empty string")
        with self._lock:
            seen_set = self._seen_set.setdefault(from_node, set())
            if msg_id in seen_set:
                raise ReplayError(f"replayed msg_id detected from {from_node}: {msg_id}")
            last_seq = self._highest_seq.get(from_node, 0)
            bitmap = self._window_bitmap.get(from_node, 0)
            if seq > last_seq:
                shift = seq - last_seq
                if shift >= REPLAY_WINDOW_BITS:
                    new_bitmap = 1
                else:
                    new_bitmap = ((bitmap << shift) | 1) & _REPLAY_WINDOW_MASK
                new_highest = seq
            else:
                diff = last_seq - seq
                if diff >= REPLAY_WINDOW_BITS:
                    raise ReplayError(
                        f"seq outside {REPLAY_WINDOW_BITS}-bit replay window from {from_node}: got {seq}, highest {last_seq}"
                    )
                if (bitmap >> diff) & 1:
                    raise ReplayError(f"replayed seq from {from_node}: got {seq}, highest {last_seq}")
                new_bitmap = bitmap | (1 << diff)
                new_highest = last_seq
            order = self._seen_order.setdefault(from_node, deque())
            seen_set.add(msg_id)
            order.append(msg_id)
            while len(order) > self._max_seen:
                oldest = order.popleft()
                seen_set.discard(oldest)
            self._highest_seq[from_node] = new_highest
            self._window_bitmap[from_node] = new_bitmap


def encrypt_envelope(
    tx_key: bytes,
    plaintext: bytes | str | dict[str, Any] | list[Any],
    *,
    from_node: str,
    to_node: str,
    seq: int,
    msg_id: str | None = None,
    cipher: str = DEFAULT_CIPHER,
) -> dict[str, Any]:
    """Encrypt plaintext into a blind-relay-safe AEAD envelope with 96-bit random nonce."""
    require_crypto()
    if cipher not in SUPPORTED_CIPHERS:
        raise E2EEError(f"unsupported cipher: {cipher!r}")
    if not isinstance(from_node, str) or not from_node.strip():
        raise E2EEError("from_node is required")
    if not isinstance(to_node, str) or not to_node.strip():
        raise E2EEError("to_node is required")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise E2EEError("seq must be a positive integer")
    clean_from = from_node.strip()
    clean_to = to_node.strip()
    clean_msg_id = (msg_id or f"msg-{secrets.token_hex(12)}").strip()
    if not clean_msg_id or len(clean_msg_id) > 128:
        raise E2EEError("msg_id must be 1..128 characters")

    if isinstance(plaintext, bytes):
        raw_pt = plaintext
    elif isinstance(plaintext, str):
        raw_pt = plaintext.encode("utf-8")
    else:
        raw_pt = json.dumps(plaintext, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    nonce = os.urandom(NONCE_BYTES)
    aad = _aead_aad(clean_from, clean_to, clean_msg_id, seq, cipher)
    aead = _make_aead(tx_key, cipher)
    ciphertext = aead.encrypt(nonce, raw_pt, aad)
    return {
        "v": ENVELOPE_VERSION,
        "cipher": cipher,
        "from_node": clean_from,
        "to_node": clean_to,
        "msg_id": clean_msg_id,
        "seq": seq,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }


def decrypt_envelope(
    rx_key: bytes,
    envelope: dict[str, Any],
    *,
    expected_from_node: str | None = None,
    expected_to_node: str | None = None,
    replay_guard: ReplayGuard | None = None,
) -> bytes:
    """Authenticate and decrypt an AEAD envelope, verifying tag BEFORE updating replay state."""
    require_crypto()
    if not isinstance(envelope, dict):
        raise DecryptionError("envelope must be a JSON object")
    if envelope.get("v") != ENVELOPE_VERSION:
        raise DecryptionError(f"unsupported envelope version: {envelope.get('v')!r}")
    cipher = envelope.get("cipher")
    if cipher not in SUPPORTED_CIPHERS:
        raise DecryptionError(f"unsupported cipher: {cipher!r}")
    from_node = envelope.get("from_node")
    to_node = envelope.get("to_node")
    msg_id = envelope.get("msg_id")
    seq = envelope.get("seq")
    if not isinstance(from_node, str) or not from_node.strip():
        raise DecryptionError("invalid from_node")
    if not isinstance(to_node, str) or not to_node.strip():
        raise DecryptionError("invalid to_node")
    if not isinstance(msg_id, str) or not msg_id.strip():
        raise DecryptionError("invalid msg_id")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise DecryptionError("invalid seq")
    if expected_from_node is not None and from_node != expected_from_node:
        raise DecryptionError("envelope from_node mismatch")
    if expected_to_node is not None and to_node != expected_to_node:
        raise DecryptionError("envelope to_node mismatch")

    try:
        nonce = base64.b64decode(str(envelope.get("nonce") or ""), validate=True)
        ciphertext = base64.b64decode(str(envelope.get("ciphertext") or ""), validate=True)
    except Exception as exc:
        raise DecryptionError("invalid base64 nonce or ciphertext") from exc
    if len(nonce) != NONCE_BYTES or len(ciphertext) < 16:
        raise DecryptionError("invalid nonce or ciphertext length")

    aad = _aead_aad(from_node, to_node, msg_id, seq, cipher)
    aead = _make_aead(rx_key, cipher)
    try:
        plaintext = aead.decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise DecryptionError("AEAD authentication failed (tampered ciphertext, AAD, or wrong key)") from exc

    # Only mutate replay state AFTER AEAD authentication succeeds.
    if replay_guard is not None:
        replay_guard.check_and_record(from_node, msg_id, seq)

    return plaintext


def decrypt_envelope_json(
    rx_key: bytes,
    envelope: dict[str, Any],
    *,
    expected_from_node: str | None = None,
    expected_to_node: str | None = None,
    replay_guard: ReplayGuard | None = None,
) -> Any:
    raw = decrypt_envelope(
        rx_key,
        envelope,
        expected_from_node=expected_from_node,
        expected_to_node=expected_to_node,
        replay_guard=replay_guard,
    )
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DecryptionError("decrypted payload is not valid UTF-8 JSON") from exc


@dataclass
class E2EESession:
    """Stateful directional E2EE session between local node and a paired peer."""

    local_node_id: str
    peer_node_id: str
    local_ed25519_pub: str
    peer_ed25519_pub: str
    tx_key: bytes
    rx_key: bytes
    sas_fingerprint: str
    room_code: str = ""
    cipher: str = DEFAULT_CIPHER
    tx_seq: int = 0
    replay_guard: ReplayGuard = field(default_factory=ReplayGuard)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def encrypt(self, payload: bytes | str | dict[str, Any] | list[Any], *, msg_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            self.tx_seq += 1
            seq = self.tx_seq
        return encrypt_envelope(
            self.tx_key,
            payload,
            from_node=self.local_node_id,
            to_node=self.peer_node_id,
            seq=seq,
            msg_id=msg_id,
            cipher=self.cipher,
        )

    def decrypt(self, envelope: dict[str, Any]) -> bytes:
        if isinstance(envelope, dict) and envelope.get("cipher") != self.cipher:
            raise DecryptionError(f"envelope cipher mismatch: expected {self.cipher!r}")
        return decrypt_envelope(
            self.rx_key,
            envelope,
            expected_from_node=self.peer_node_id,
            expected_to_node=self.local_node_id,
            replay_guard=self.replay_guard,
        )

    def decrypt_json(self, envelope: dict[str, Any]) -> Any:
        if isinstance(envelope, dict) and envelope.get("cipher") != self.cipher:
            raise DecryptionError(f"envelope cipher mismatch: expected {self.cipher!r}")
        return decrypt_envelope_json(
            self.rx_key,
            envelope,
            expected_from_node=self.peer_node_id,
            expected_to_node=self.local_node_id,
            replay_guard=self.replay_guard,
        )

    def to_storage_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "local_node_id": self.local_node_id,
                "peer_node_id": self.peer_node_id,
                "local_ed25519_pub": self.local_ed25519_pub,
                "peer_ed25519_pub": self.peer_ed25519_pub,
                "tx_key_hex": self.tx_key.hex(),
                "rx_key_hex": self.rx_key.hex(),
                "sas_fingerprint": self.sas_fingerprint,
                "room_code": self.room_code,
                "cipher": self.cipher,
                "tx_seq": self.tx_seq,
                "rx_highest_seq": self.replay_guard.highest_seq(self.peer_node_id),
                "rx_window_bitmap": self.replay_guard.window_bitmap(self.peer_node_id),
            }

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> "E2EESession":
        guard = ReplayGuard()
        rx_hi = int(data.get("rx_highest_seq") or 0)
        raw_bm = data.get("rx_window_bitmap")
        parsed_bm = int(raw_bm) if (isinstance(raw_bm, int) and not isinstance(raw_bm, bool)) else None
        if rx_hi > 0:
            guard.set_peer_cursor(str(data["peer_node_id"]), rx_hi, window_bitmap=parsed_bm)
        return cls(
            local_node_id=str(data["local_node_id"]),
            peer_node_id=str(data["peer_node_id"]),
            local_ed25519_pub=str(data["local_ed25519_pub"]),
            peer_ed25519_pub=str(data["peer_ed25519_pub"]),
            tx_key=bytes.fromhex(str(data["tx_key_hex"])),
            rx_key=bytes.fromhex(str(data["rx_key_hex"])),
            sas_fingerprint=str(data.get("sas_fingerprint") or ""),
            room_code=str(data.get("room_code") or ""),
            cipher=str(data.get("cipher") or DEFAULT_CIPHER),
            tx_seq=int(data.get("tx_seq") or 0),
            replay_guard=guard,
        )


# ---------------------------------------------------------------------------
# Private Local Session Storage (`<state>/e2ee-sessions.json`, 0o600 + File Lock)
# ---------------------------------------------------------------------------

_SESSION_FILE_LOCKS_GUARD = threading.Lock()
_SESSION_FILE_LOCKS: dict[str, threading.RLock] = {}
_SESSION_LOCK_STATE = threading.local()


@contextmanager
def e2ee_sessions_lock(state_dir: str | Path, *, timeout: float = 10.0):
    """Cross-process + thread-reentrant exclusive lock for `<state>/e2ee-sessions.json`."""
    state = Path(state_dir)
    ensure_private_dir(state, parents=True, exist_ok=True)
    lock_key = str(state.resolve(strict=False))
    with _SESSION_FILE_LOCKS_GUARD:
        tlock = _SESSION_FILE_LOCKS.get(lock_key)
        if tlock is None:
            tlock = threading.RLock()
            _SESSION_FILE_LOCKS[lock_key] = tlock

    with tlock:
        held: dict[str, int] = getattr(_SESSION_LOCK_STATE, "held", None)
        if held is None:
            held = {}
            _SESSION_LOCK_STATE.held = held
        if held.get(lock_key, 0) > 0:
            held[lock_key] += 1
            try:
                yield
            finally:
                held[lock_key] -= 1
            return

        lock_path = state / ".e2ee-sessions.lock"
        if lock_path.is_symlink():
            raise E2EEError("e2ee session lock file cannot be a symlink")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        ensure_private_file_permissions(lock_path, 0o600)
        locked = False
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            elif os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                deadline = time.monotonic() + max(0.5, float(timeout))
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("timed out acquiring e2ee-sessions.json lock") from None
                        time.sleep(0.01)
            held[lock_key] = 1
            yield
        finally:
            held.pop(lock_key, None)
            if locked:
                try:
                    if os.name == "posix":
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                    elif os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass


def _read_sessions_file(state_dir: str | Path) -> dict[str, dict[str, Any]]:
    path = Path(state_dir) / E2EE_SESSIONS_FILE
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_e2ee_session(
    state_dir: str | Path,
    session: E2EESession,
    *,
    update_mode: str = "all",
) -> None:
    """Persist a peer E2EE session atomically under cross-process lock to `<state>/e2ee-sessions.json`."""
    state = Path(state_dir)
    with e2ee_sessions_lock(state):
        all_sessions = _read_sessions_file(state)
        new_entry = session.to_storage_dict()
        existing = all_sessions.get(session.peer_node_id)
        same_keys = (
            isinstance(existing, dict)
            and existing.get("tx_key_hex") == new_entry["tx_key_hex"]
            and existing.get("rx_key_hex") == new_entry["rx_key_hex"]
        )
        if same_keys and update_mode in {"tx", "rx"}:
            assert isinstance(existing, dict)
            disk_tx = int(existing.get("tx_seq") or 0)
            disk_rx_hi = int(existing.get("rx_highest_seq") or 0)
            disk_bm_raw = existing.get("rx_window_bitmap")
            disk_rx_bm = (
                int(disk_bm_raw)
                if (isinstance(disk_bm_raw, int) and not isinstance(disk_bm_raw, bool))
                else (((1 << min(disk_rx_hi, REPLAY_WINDOW_BITS)) - 1) if disk_rx_hi > 0 else 0)
            )
            if update_mode == "tx":
                new_entry["tx_seq"] = max(disk_tx, int(new_entry["tx_seq"]))
                new_entry["rx_highest_seq"] = disk_rx_hi
                new_entry["rx_window_bitmap"] = disk_rx_bm
            else:
                merged_hi, merged_bm = _merge_rx_window(
                    disk_rx_hi,
                    disk_rx_bm,
                    int(new_entry["rx_highest_seq"]),
                    int(new_entry["rx_window_bitmap"]),
                )
                new_entry["tx_seq"] = max(disk_tx, int(new_entry["tx_seq"]))
                new_entry["rx_highest_seq"] = merged_hi
                new_entry["rx_window_bitmap"] = merged_bm
        all_sessions[session.peer_node_id] = new_entry
        raw = (json.dumps(all_sessions, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _atomic_write_private_bytes(state / E2EE_SESSIONS_FILE, raw)


def delete_e2ee_session(state_dir: str | Path, peer_node_id: str) -> bool:
    """Atomically delete a peer E2EE session under cross-process lock."""
    clean_id = str(peer_node_id or "").strip().lower()
    if not clean_id:
        return False
    state = Path(state_dir)
    path = state / E2EE_SESSIONS_FILE
    if not path.is_file() or path.is_symlink():
        return False
    with e2ee_sessions_lock(state):
        all_sessions = _read_sessions_file(state)
        keys_to_remove = [k for k in all_sessions.keys() if str(k).strip().lower() == clean_id]
        if not keys_to_remove:
            return False
        for k in keys_to_remove:
            all_sessions.pop(k, None)
        raw = (json.dumps(all_sessions, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _atomic_write_private_bytes(path, raw)
        return True


def load_e2ee_session(state_dir: str | Path, peer_node_id: str) -> E2EESession | None:
    """Load a persisted peer E2EE session from `<state>/e2ee-sessions.json`."""
    state = Path(state_dir)
    path = state / E2EE_SESSIONS_FILE
    if not path.is_file() or path.is_symlink():
        return None
    with e2ee_sessions_lock(state):
        all_sessions = _read_sessions_file(state)
    entry = all_sessions.get(peer_node_id)
    if not isinstance(entry, dict):
        return None
    try:
        return E2EESession.from_storage_dict(entry)
    except (KeyError, ValueError):
        return None


def list_e2ee_sessions(state_dir: str | Path) -> dict[str, E2EESession]:
    """Load all persisted peer E2EE sessions."""
    state = Path(state_dir)
    path = state / E2EE_SESSIONS_FILE
    if not path.is_file() or path.is_symlink():
        return {}
    with e2ee_sessions_lock(state):
        all_sessions = _read_sessions_file(state)
    result: dict[str, E2EESession] = {}
    for peer_id, entry in all_sessions.items():
        if not isinstance(entry, dict):
            continue
        try:
            result[peer_id] = E2EESession.from_storage_dict(entry)
        except (KeyError, ValueError):
            continue
    return result


# ---------------------------------------------------------------------------
# Rendezvous HTTP Request Ed25519 Authentication (v2 with X-Avalon-Node + Nonce)
# ---------------------------------------------------------------------------

class RequestNonceCache:
    """Bounded thread-safe TTL cache rejecting replayed HTTP Ed25519 request nonces."""

    def __init__(self, *, max_entries: int = 16384) -> None:
        self._max_entries = max(256, int(max_entries))
        self._lock = threading.Lock()
        self._seen: OrderedDict[tuple[str, str], float] = OrderedDict()

    def check_and_record(
        self,
        node_id: str,
        nonce: str,
        *,
        now: float | None = None,
        ttl: float = MAX_REQUEST_CLOCK_SKEW_SECONDS * 2.0,
    ) -> bool:
        ts = time.time() if now is None else float(now)
        key = (str(node_id or "").strip().lower(), str(nonce or "").strip())
        if not key[0] or not key[1]:
            return False
        with self._lock:
            # Prune expired entries from the head (oldest first).
            while self._seen:
                _, exp = next(iter(self._seen.items()))
                if exp <= ts:
                    self._seen.popitem(last=False)
                else:
                    break
            existing_exp = self._seen.get(key)
            if existing_exp is not None and existing_exp > ts:
                return False
            self._seen[key] = ts + max(10.0, float(ttl))
            self._seen.move_to_end(key)
            while len(self._seen) > self._max_entries:
                self._seen.popitem(last=False)
            return True


def canonical_request_bytes(
    method: str,
    path: str,
    timestamp_str: str,
    body: bytes = b"",
    *,
    query: str = "",
    node_id: str = "",
    nonce: str = "",
) -> bytes:
    """Canonical bytes signed by a node's Ed25519 key for Rendezvous/Peer HTTP requests.

    When `nonce` is provided (v2), binds `X-Avalon-Node` and `X-Avalon-Nonce` under
    `REQUEST_AUTH_DOMAIN_V2` to prevent header swapping and HTTP replay attacks.
    """
    target = f"{path}?{query}" if query else path
    body_hash = hashlib.sha256(body).hexdigest()
    clean_nonce = str(nonce or "").strip()
    if clean_nonce:
        clean_node = str(node_id or "").strip().lower()
        canonical = (
            f"{REQUEST_AUTH_DOMAIN_V2}\n{method.upper()}\n{target}\n"
            f"{timestamp_str}\n{clean_node}\n{clean_nonce}\n{body_hash}"
        )
        return canonical.encode("utf-8")
    canonical = f"{REQUEST_AUTH_DOMAIN}\n{method.upper()}\n{target}\n{timestamp_str}\n{body_hash}"
    return canonical.encode("utf-8")


def sign_rendezvous_headers(
    ed25519_priv: Ed25519PrivateKey,
    *,
    node_id: str,
    method: str,
    path: str,
    body: bytes = b"",
    query: str = "",
    timestamp_str: str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Build Ed25519-signed v2 request headers (binding node_id + nonce) for Rendezvous & Peer HTTP calls."""
    require_crypto()
    clean_node = node_id.strip()
    ts = timestamp_str if timestamp_str is not None else str(int(time.time()))
    eff_nonce = secrets.token_hex(16) if nonce is None else str(nonce).strip()
    pub_hex = identity_public_hex(ed25519_priv)
    msg = canonical_request_bytes(
        method,
        path,
        ts,
        body,
        query=query,
        node_id=clean_node,
        nonce=eff_nonce,
    )
    sig_hex = sign_bytes(ed25519_priv, msg)
    headers = {
        "X-Avalon-Node": clean_node,
        "X-Avalon-PubKey": pub_hex,
        "X-Avalon-Timestamp": ts,
        "X-Avalon-Signature": sig_hex,
    }
    if eff_nonce:
        headers["X-Avalon-Nonce"] = eff_nonce
    return headers


def verify_rendezvous_request(
    *,
    node_id: str,
    pub_hex: str,
    timestamp_str: str,
    signature_hex: str,
    method: str,
    path: str,
    body: bytes = b"",
    query: str = "",
    nonce: str = "",
    nonce_cache: RequestNonceCache | None = None,
    allow_legacy_v1: bool = False,
    now: float | None = None,
    max_skew: float = MAX_REQUEST_CLOCK_SKEW_SECONDS,
) -> bool:
    """Verify Ed25519 request authentication with bounded clock skew, node binding, and replay cache."""
    clean_node = str(node_id or "").strip().lower()
    if not clean_node or not pub_hex or not timestamp_str or not signature_hex:
        return False
    try:
        ts = float(timestamp_str)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(ts):
        return False
    current = time.time() if now is None else float(now)
    if not math.isfinite(current):
        return False
    if abs(current - ts) > max_skew:
        return False

    clean_nonce = str(nonce or "").strip()
    if clean_nonce:
        if not _REQUEST_NONCE_RE.fullmatch(clean_nonce):
            return False
        msg = canonical_request_bytes(
            method,
            path,
            timestamp_str,
            body,
            query=query,
            node_id=clean_node,
            nonce=clean_nonce,
        )
        if not verify_signature(pub_hex, signature_hex, msg):
            return False
        if nonce_cache is not None:
            return nonce_cache.check_and_record(
                clean_node,
                clean_nonce,
                now=current,
                ttl=max(max_skew * 2.0, 60.0),
            )
        return True

    if not allow_legacy_v1:
        return False
    msg = canonical_request_bytes(method, path, timestamp_str, body, query=query)
    if not verify_signature(pub_hex, signature_hex, msg):
        return False
    if nonce_cache is not None:
        return nonce_cache.check_and_record(
            clean_node,
            f"v1:{str(signature_hex).strip().lower()}",
            now=current,
            ttl=max(max_skew * 2.0, 60.0),
        )
    return True
