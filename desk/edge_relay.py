"""Self-hostable Zero-Inbound-Port Cloud Edge Relay, Rendezvous & E2EE Blind Relay.

Deploy on any public VPS / Docker / Fly / Cloudflare container so local Avalon PCs
keep ZERO public inbound ports open:
1. Legacy OAuth 2.1 MCP + Webhook outbound tunnel (`/edge/poll`, `/edge/reply`, `/mcp`, `/webhook/*`).
2. v3.3 Official Rendezvous & E2EE Blind Relay (`/rendezvous/*`, `/relay/send`, `/relay/poll`):
   - SQLite persistence (`<state>/edge_relay.sqlite`, `configure_connection(..., set_journal=True)`).
   - 5-minute TTL pairing rooms (`6digit` single-use rate-limited & `8char` unambiguous alphabet)
     exchanging Ed25519-signed ephemeral X25519 public keys with zero third-party snooping.
   - Zero-knowledge blind ciphertext mailboxes: the server verifies ONLY Ed25519 request
     signatures, size caps, and TTLs, and NEVER possesses keys or decrypts plaintext.
"""
from __future__ import annotations

import argparse
import base64
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import e2ee
from .fs_compat import ensure_private_dir
from .member_registry import FORM_ID_RE, VISUAL_PRESETS
from .public_text import PRIVATE_MATERIAL
from .sqlite_compat import configure_connection


MAX_BODY_BYTES = 256 * 1024
MAX_BLIND_ENVELOPE_BYTES = 192 * 1024
MAX_WAIT_SECONDS = 25.0
MAX_QUEUE_PER_NODE = 256
MAX_CLOCK_SKEW_SECONDS = 120.0
DEFAULT_TOKEN_TTL_SECONDS = 900
DEFAULT_CODE_TTL_SECONDS = 120
DEFAULT_REQUEST_TIMEOUT = 20.0

DEFAULT_PAIR_TTL_SECONDS = 300
MIN_PAIR_TTL_SECONDS = 15
MAX_PAIR_TTL_SECONDS = 300

DEFAULT_MAILBOX_TTL_SECONDS = 3600
MIN_MAILBOX_TTL_SECONDS = 10
MAX_MAILBOX_TTL_SECONDS = 86400

DEFAULT_PAIR_RATE_LIMIT_MAX = 5
DEFAULT_PAIR_RATE_LIMIT_WINDOW = 60.0
UNIFIED_PAIR_ERROR_MSG = "pairing room unavailable or unauthorized"
TLS_HANDSHAKE_TIMEOUT_SECONDS = 5.0
MAX_ACTIVE_ROOMS_PER_CREATOR = 16

NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,47}$")

SUPPORTED_SCOPES = (
    "mcp:read",
    "mcp:tools",
    "roundtable:read",
    "roundtable:write",
    "handoff:read",
    "handoff:write",
    "webhook:ingest",
)

RENDEZVOUS_SCHEMA = """
CREATE TABLE IF NOT EXISTS rendezvous_nodes (
    node_id TEXT PRIMARY KEY,
    ed25519_pub TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    form_id TEXT NOT NULL DEFAULT 'knight',
    role_title TEXT NOT NULL DEFAULT '',
    visual_preset TEXT NOT NULL DEFAULT '',
    persona_meta_json TEXT NOT NULL DEFAULT '{}',
    endpoints_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pairing_rooms (
    room_code TEXT PRIMARY KEY,
    code_format TEXT NOT NULL,
    status TEXT NOT NULL,
    creator_node_id TEXT NOT NULL,
    creator_ed25519_pub TEXT NOT NULL,
    creator_x25519_pub TEXT NOT NULL,
    creator_offer_sig TEXT NOT NULL,
    creator_offer_expires TEXT NOT NULL,
    creator_display_name TEXT NOT NULL DEFAULT '',
    creator_form TEXT NOT NULL DEFAULT 'knight',
    creator_role_title TEXT NOT NULL DEFAULT '',
    creator_visual_preset TEXT NOT NULL DEFAULT '',
    creator_persona_meta_json TEXT NOT NULL DEFAULT '{}',
    creator_endpoints_json TEXT NOT NULL DEFAULT '[]',
    creator_confirmed INTEGER NOT NULL DEFAULT 0,
    joiner_node_id TEXT,
    joiner_ed25519_pub TEXT,
    joiner_x25519_pub TEXT,
    joiner_offer_sig TEXT,
    joiner_offer_expires TEXT,
    joiner_display_name TEXT NOT NULL DEFAULT '',
    joiner_form TEXT NOT NULL DEFAULT 'traveler',
    joiner_role_title TEXT NOT NULL DEFAULT '',
    joiner_visual_preset TEXT NOT NULL DEFAULT '',
    joiner_persona_meta_json TEXT NOT NULL DEFAULT '{}',
    joiner_endpoints_json TEXT NOT NULL DEFAULT '[]',
    joiner_confirmed INTEGER NOT NULL DEFAULT 0,
    sas_fingerprint TEXT,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS pairing_rooms_expires
    ON pairing_rooms(expires_at);

CREATE TABLE IF NOT EXISTS paired_links (
    node_a TEXT NOT NULL,
    node_b TEXT NOT NULL,
    sas_fingerprint TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (node_a, node_b)
);

CREATE TABLE IF NOT EXISTS blind_mailboxes (
    msg_id TEXT PRIMARY KEY,
    to_node_id TEXT NOT NULL,
    from_node_id TEXT NOT NULL,
    from_ed25519_pub TEXT NOT NULL,
    envelope_json TEXT NOT NULL,
    signature TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS blind_mailboxes_recipient
    ON blind_mailboxes(to_node_id, delivered, created_at);
CREATE INDEX IF NOT EXISTS blind_mailboxes_expires
    ON blind_mailboxes(expires_at);
"""


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _loads_json_strict(text: str) -> Any:
    return json.loads(
        text,
        parse_constant=_reject_json_constant,
        parse_float=_parse_float_strict,
    )


def _parse_int_strict(raw: Any, *, field: str = "value") -> int:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"invalid {field}")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError(f"invalid {field}")
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid {field}") from exc


def _parse_float_strict(raw: Any, *, field: str = "value") -> float:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"invalid {field}")
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid {field}") from exc
    if not math.isfinite(val):
        raise ValueError(f"invalid {field}")
    return val


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + padding)


def pkce_s256_challenge(verifier: str) -> str:
    """Compute RFC 7636 S256 PKCE code challenge from code_verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return _b64url_encode(digest)


def compute_edge_signature(secret: str, method: str, path: str, timestamp_str: str, body: bytes) -> str:
    """Canonical HMAC-SHA256 signature for outbound-only node tunnel requests."""
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"{method.upper()}\n{path}\n{timestamp_str}\n{body_hash}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_edge_signature(
    secret: str,
    method: str,
    path: str,
    timestamp_str: str,
    body: bytes,
    provided_signature: str,
    *,
    now: float | None = None,
    max_skew: float = MAX_CLOCK_SKEW_SECONDS,
) -> bool:
    if not secret or not timestamp_str or not provided_signature:
        return False
    try:
        ts = float(timestamp_str)
    except ValueError:
        return False
    if not math.isfinite(ts):
        return False
    current = time.time() if now is None else now
    if abs(current - ts) > max_skew:
        return False
    expected = compute_edge_signature(secret, method, path, timestamp_str, body)
    return hmac.compare_digest(expected, provided_signature.strip())


def compute_webhook_signature(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(secret: str, body: bytes, provided_signature: str) -> bool:
    if not secret or not provided_signature:
        return False
    expected = compute_webhook_signature(secret, body)
    return hmac.compare_digest(expected, provided_signature.strip())


def _is_forbidden_endpoint_host(host: str) -> bool:
    clean = str(host or "").strip().lower()
    if not clean or "%" in clean:
        return True
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved)


def _sanitize_endpoints(raw: Any, *, strict: bool = False) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        if strict:
            raise ValueError("endpoints must be a list")
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw[:16]:
        if isinstance(item, str) and item.strip():
            url = item.strip()[:256]
            parsed = urlsplit(url)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and not parsed.username
                and not parsed.password
                and not parsed.query
                and not parsed.fragment
                and parsed.path in {"", "/"}
            ):
                host = parsed.hostname.strip()
                if _is_forbidden_endpoint_host(host):
                    continue
                try:
                    port = parsed.port or (443 if parsed.scheme == "https" else 80)
                except ValueError:
                    continue
                if not 1 <= port <= 65535:
                    continue
                host_fmt = f"[{host}]" if ":" in host else host
                clean_url = f"{parsed.scheme}://{host_fmt}:{port}"
                if clean_url not in seen:
                    seen.add(clean_url)
                    out.append({"kind": "unknown", "host": host, "port": port, "url": clean_url})
        elif isinstance(item, dict):
            url = str(item.get("url") or "").strip()[:256]
            host = str(item.get("host") or item.get("ip") or "").strip()[:128]
            kind = str(item.get("kind") or "unknown").strip().lower()[:24]
            if kind not in {"lan", "tailscale", "direct", "unknown"}:
                kind = "unknown"
            explicit_port: int | None = None
            if "port" in item:
                raw_port = item["port"]
                try:
                    parsed_port = _parse_int_strict(raw_port, field="endpoint port")
                except ValueError:
                    if strict:
                        raise ValueError("invalid endpoint port") from None
                    explicit_port = None
                else:
                    if not 1 <= parsed_port <= 65535:
                        if strict:
                            raise ValueError("invalid endpoint port")
                        explicit_port = None
                    else:
                        explicit_port = parsed_port
            scheme = "https"
            if url:
                parsed = urlsplit(url)
                if (
                    parsed.scheme not in {"http", "https"}
                    or not parsed.hostname
                    or parsed.username
                    or parsed.password
                    or parsed.query
                    or parsed.fragment
                    or parsed.path not in {"", "/"}
                ):
                    continue
                url_host = parsed.hostname.strip()
                if host and host.lower() != url_host.lower():
                    # Reject mismatched host vs url (SSRF smuggling).
                    if strict:
                        raise ValueError("endpoint host and url mismatch")
                    continue
                try:
                    url_port = parsed.port
                except ValueError:
                    if strict:
                        raise ValueError("invalid endpoint url port") from None
                    continue
                if explicit_port is not None and url_port is not None and explicit_port != url_port:
                    if strict:
                        raise ValueError("endpoint port and url mismatch")
                    continue
                scheme = parsed.scheme
                host = url_host
                port = url_port or explicit_port or (443 if scheme == "https" else 80)
            elif host:
                port = explicit_port if explicit_port is not None else 8767
            else:
                continue
            if not 1 <= port <= 65535 or _is_forbidden_endpoint_host(host):
                if strict:
                    raise ValueError("forbidden or invalid endpoint host")
                continue
            host_fmt = f"[{host}]" if ":" in host else host
            rebuilt_url = f"{scheme}://{host_fmt}:{port}"
            if rebuilt_url not in seen:
                seen.add(rebuilt_url)
                out.append({"kind": kind, "host": host, "port": port, "url": rebuilt_url})
    return out


def _sanitize_node_id(raw: Any) -> str | None:
    text = str(raw or "").strip().lower()
    if not NODE_ID_RE.fullmatch(text):
        return None
    return text


def _sanitize_form_id(raw: Any, *, default: str = "knight") -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return default
    if FORM_ID_RE.fullmatch(text):
        return text
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", text).strip("-_")[:32]
    if cleaned and FORM_ID_RE.fullmatch(cleaned):
        return cleaned
    return default


def _sanitize_role_title(raw: Any) -> str:
    text = str(raw or "").strip()[:80]
    if not text or PRIVATE_MATERIAL.search(text):
        return ""
    return text


def _sanitize_visual_preset(raw: Any, *, fallback: str = "") -> str:
    text = str(raw or "").strip().lower()
    return text if text in VISUAL_PRESETS else fallback


def _sanitize_persona_meta(raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("display_name", "role_title", "persona_prompt", "visual_preset", "accent_tone", "en", "form_id"):
        val = str(raw.get(key) or "").strip()[:2000 if key == "persona_prompt" else 120]
        if not val or PRIVATE_MATERIAL.search(val):
            continue
        if key == "visual_preset":
            val = _sanitize_visual_preset(val, fallback="knight")
        out[key] = val
    caps_raw = raw.get("capabilities")
    if isinstance(caps_raw, list):
        caps: list[str] = []
        for item in caps_raw[:16]:
            s = str(item or "").strip()[:64]
            if s and not PRIVATE_MATERIAL.search(s):
                caps.append(s)
        if caps:
            out["capabilities"] = caps
    encoded = json.dumps(out, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > 4096:
        out.pop("persona_prompt", None)
    return out


def _load_persona_meta_json(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _decode_offer_expires(raw: Any) -> int | float | str:
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            return int(text)
        return text
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, float) and math.isfinite(raw):
        return raw
    raise ValueError("invalid offer_expires")


def _encode_offer_expires(val: int | float | str) -> str:
    return json.dumps(val, ensure_ascii=False, allow_nan=False)


def _load_offer_expires(raw: str | None) -> int | float | str:
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, (int, float, str)) and not isinstance(parsed, bool):
            return parsed
    except ValueError:
        pass
    return raw


class RendezvousStore:
    """ntfs3-safe SQLite store for Rendezvous nodes, pairing rooms, and blind E2EE mailboxes."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        rate_limit_max: int = DEFAULT_PAIR_RATE_LIMIT_MAX,
        rate_limit_window: float = DEFAULT_PAIR_RATE_LIMIT_WINDOW,
    ) -> None:
        self.db_path = ":memory:" if str(db_path) == ":memory:" else Path(db_path)
        self._is_memory = str(self.db_path) == ":memory:"
        self._lock = threading.Lock()
        self._mem_conn: sqlite3.Connection | None = None
        self._mailbox_conds: dict[str, threading.Condition] = {}
        self._rate_failures: dict[str, deque[float]] = {}
        self.rate_limit_max = max(1, int(rate_limit_max))
        self.rate_limit_window = max(1.0, float(rate_limit_window))
        self._shutdown = False

        if self._is_memory:
            conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            configure_connection(conn, ":memory:", timeout_ms=10000, set_journal=True)
            conn.executescript(RENDEZVOUS_SCHEMA)
            self._migrate_schema(conn)
            self._mem_conn = conn
        else:
            assert isinstance(self.db_path, Path)
            ensure_private_dir(self.db_path.parent, parents=True, exist_ok=True)
            with self._connect(set_journal=True) as conn:
                conn.executescript(RENDEZVOUS_SCHEMA)
                self._migrate_schema(conn)

    def close(self) -> None:
        self.shutdown_waiters()
        with self._lock:
            conn = self._mem_conn
            self._mem_conn = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        with self._write_tx(conn):
            node_cols = {r[1] for r in conn.execute("PRAGMA table_info(rendezvous_nodes)").fetchall()}
            for col, typ in (
                ("role_title", "TEXT NOT NULL DEFAULT ''"),
                ("visual_preset", "TEXT NOT NULL DEFAULT ''"),
                ("persona_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if col not in node_cols:
                    try:
                        conn.execute(f"ALTER TABLE rendezvous_nodes ADD COLUMN {col} {typ}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
            room_cols = {r[1] for r in conn.execute("PRAGMA table_info(pairing_rooms)").fetchall()}
            for col, typ in (
                ("creator_role_title", "TEXT NOT NULL DEFAULT ''"),
                ("creator_visual_preset", "TEXT NOT NULL DEFAULT ''"),
                ("creator_persona_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("joiner_role_title", "TEXT NOT NULL DEFAULT ''"),
                ("joiner_visual_preset", "TEXT NOT NULL DEFAULT ''"),
                ("joiner_persona_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("failed_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col not in room_cols:
                    try:
                        conn.execute(f"ALTER TABLE pairing_rooms ADD COLUMN {col} {typ}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise

    @contextmanager
    def _write_tx(self, conn: sqlite3.Connection):
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        else:
            if conn.in_transaction:
                conn.execute("COMMIT")

    @contextmanager
    def _connect(self, *, set_journal: bool = False):
        if self._is_memory:
            assert self._mem_conn is not None
            with self._lock:
                yield self._mem_conn
            return
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            configure_connection(conn, self.db_path, timeout_ms=10000, set_journal=set_journal)
            yield conn
        finally:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            conn.close()

    def _mailbox_condition(self, node_id: str) -> threading.Condition:
        with self._lock:
            cond = self._mailbox_conds.get(node_id)
            if cond is None:
                cond = threading.Condition()
                self._mailbox_conds[node_id] = cond
            return cond

    def _notify_mailbox(self, node_id: str) -> None:
        with self._lock:
            cond = self._mailbox_conds.get(node_id)
        if cond is not None:
            with cond:
                cond.notify_all()

    def shutdown_waiters(self) -> None:
        self._shutdown = True
        with self._lock:
            conds = list(self._mailbox_conds.values())
        for cond in conds:
            with cond:
                cond.notify_all()

    def _prune_rate_locked(self, now: float) -> None:
        cutoff = now - self.rate_limit_window
        empty: list[str] = []
        for key, bucket in self._rate_failures.items():
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if not bucket:
                empty.append(key)
        for key in empty:
            self._rate_failures.pop(key, None)

    def _check_rate_limit(self, client_key: str, *, now: float) -> bool:
        if not client_key:
            return True
        with self._lock:
            self._prune_rate_locked(now)
            bucket = self._rate_failures.get(client_key)
            if not bucket:
                return True
            return len(bucket) < self.rate_limit_max

    def _record_rate_failure(self, client_key: str, *, now: float) -> None:
        if not client_key:
            return
        with self._lock:
            self._prune_rate_locked(now)
            bucket = self._rate_failures.setdefault(client_key, deque())
            bucket.append(now)

    def _assert_node_key_binding(
        self,
        conn: sqlite3.Connection,
        node_id: str,
        pub_hex: str,
        *,
        require_registered: bool = False,
    ) -> bool:
        row = conn.execute(
            "SELECT ed25519_pub FROM rendezvous_nodes WHERE node_id=?",
            (node_id,),
        ).fetchone()
        if row is None:
            return not require_registered
        return hmac.compare_digest(str(row["ed25519_pub"]).lower(), pub_hex.lower())

    def _upsert_node_locked(
        self,
        conn: sqlite3.Connection,
        *,
        node_id: str,
        ed25519_pub: str,
        display_name: str,
        form_id: str,
        endpoints: list[dict[str, Any]],
        now: float,
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        if not self._assert_node_key_binding(conn, node_id, ed25519_pub):
            return False, "node_id is already bound to a different Ed25519 identity key"
        existing = conn.execute(
            "SELECT display_name, form_id, role_title, visual_preset, persona_meta_json, endpoints_json, created_at FROM rendezvous_nodes WHERE node_id=?",
            (node_id,),
        ).fetchone()
        eff_name = display_name or (existing["display_name"] if existing else node_id)
        eff_form = _sanitize_form_id(form_id, default=(existing["form_id"] if existing else "knight"))
        eff_role = role_title or (existing["role_title"] if existing else "")
        eff_preset = visual_preset or (existing["visual_preset"] if existing else "")
        clean_meta = _sanitize_persona_meta(persona_meta)
        eff_meta_json = (
            json.dumps(clean_meta, ensure_ascii=False)
            if clean_meta
            else (existing["persona_meta_json"] if existing else "{}")
        )
        eff_eps = json.dumps(endpoints, ensure_ascii=False) if endpoints or existing is None else existing["endpoints_json"]
        created_at = float(existing["created_at"]) if existing else now
        conn.execute(
            """
            INSERT INTO rendezvous_nodes(
                node_id, ed25519_pub, display_name, form_id, role_title, visual_preset, persona_meta_json,
                endpoints_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
                display_name=excluded.display_name,
                form_id=excluded.form_id,
                role_title=CASE WHEN excluded.role_title<>'' THEN excluded.role_title ELSE rendezvous_nodes.role_title END,
                visual_preset=CASE WHEN excluded.visual_preset<>'' THEN excluded.visual_preset ELSE rendezvous_nodes.visual_preset END,
                persona_meta_json=CASE WHEN excluded.persona_meta_json NOT IN ('', '{}') THEN excluded.persona_meta_json ELSE rendezvous_nodes.persona_meta_json END,
                endpoints_json=excluded.endpoints_json,
                updated_at=excluded.updated_at
            """,
            (node_id, ed25519_pub.lower(), eff_name[:80], eff_form[:32], eff_role[:80], eff_preset[:32], eff_meta_json, eff_eps, created_at, now),
        )
        return True, ""

    def register_node(
        self,
        *,
        node_id: str,
        ed25519_pub: str,
        display_name: str = "",
        form_id: str = "knight",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        endpoints: Any = None,
        now: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_id = _sanitize_node_id(node_id)
        if not clean_id:
            return 400, {"error": "invalid node_id"}
        try:
            e2ee.validate_ed25519_pub_hex(ed25519_pub)
        except e2ee.E2EEError as exc:
            return 400, {"error": str(exc)}
        clean_form = _sanitize_form_id(form_id, default="knight")
        clean_role = _sanitize_role_title(role_title)
        clean_preset = _sanitize_visual_preset(visual_preset, fallback="")
        clean_meta = _sanitize_persona_meta(persona_meta)
        try:
            clean_eps = _sanitize_endpoints(endpoints, strict=True)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            with self._write_tx(conn):
                ok, err = self._upsert_node_locked(
                    conn,
                    node_id=clean_id,
                    ed25519_pub=ed25519_pub.lower(),
                    display_name=str(display_name or "").strip()[:80],
                    form_id=clean_form,
                    role_title=clean_role,
                    visual_preset=clean_preset,
                    persona_meta=clean_meta,
                    endpoints=clean_eps,
                    now=ts,
                )
                if not ok:
                    conn.execute("ROLLBACK")
                    return 403, {"error": err}
        return 200, {
            "ok": True,
            "node_id": clean_id,
            "ed25519_pub": ed25519_pub.lower(),
            "display_name": str(display_name or "").strip()[:80] or clean_id,
            "form_id": clean_form,
            "role_title": clean_role,
            "visual_preset": clean_preset,
            "persona_meta": clean_meta,
            "endpoints": clean_eps,
            "updated_at": _iso_utc(ts),
        }

    def create_pairing_room(
        self,
        *,
        creator_node_id: str,
        creator_ed25519_pub: str,
        creator_x25519_pub: str,
        offer_signature: str,
        offer_expires_at: Any,
        code: str | None = None,
        code_format: str = "6digit",
        ttl_seconds: int = DEFAULT_PAIR_TTL_SECONDS,
        display_name: str = "",
        form_id: str = "knight",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        endpoints: Any = None,
        now: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_id = _sanitize_node_id(creator_node_id)
        if not clean_id:
            return 400, {"error": "invalid node_id"}
        fmt = str(code_format or "6digit").strip().lower()
        if fmt not in e2ee.ROOM_CODE_FORMATS:
            return 400, {"error": "code_format must be '6digit' or '8char'"}
        ts = time.time() if now is None else float(now)
        try:
            ttl_val = _parse_int_strict(ttl_seconds, field="ttl_seconds")
        except ValueError:
            return 400, {"error": "invalid ttl_seconds"}
        ttl = max(MIN_PAIR_TTL_SECONDS, min(ttl_val, MAX_PAIR_TTL_SECONDS))

        try:
            clean_eps = _sanitize_endpoints(endpoints, strict=True)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        explicit_code = None
        if code is not None and str(code).strip():
            try:
                explicit_code = e2ee.normalize_room_code(str(code))
            except e2ee.E2EEError as exc:
                return 400, {"error": str(exc)}
            detected = e2ee.detect_room_code_format(explicit_code)
            if detected is None:
                return 400, {"error": "room code does not match 6digit or 8char format"}
            fmt = detected

        # Verify creator's Ed25519-signed ephemeral X25519 offer.
        expected_code_in_sig = explicit_code if explicit_code is not None else ""
        try:
            verified = e2ee.verify_signed_key_offer(
                {
                    "node_id": clean_id,
                    "room_code": expected_code_in_sig,
                    "ed25519_pub": creator_ed25519_pub,
                    "x25519_pub": creator_x25519_pub,
                    "expires_at": offer_expires_at,
                    "signature": offer_signature,
                },
                expected_room_code=expected_code_in_sig,
                expected_node_id=clean_id,
                expected_ed25519_pub=creator_ed25519_pub,
                now=ts,
            )
        except e2ee.E2EEError as exc:
            return 400, {"error": f"invalid creator key offer: {exc}"}

        expires_epoch = min(ts + ttl, float(verified["expires_epoch"]))
        if expires_epoch <= ts:
            return 400, {"error": "pairing offer already expired"}

        clean_form = _sanitize_form_id(form_id, default="knight")
        clean_role = _sanitize_role_title(role_title)
        clean_preset = _sanitize_visual_preset(visual_preset, fallback="")
        clean_meta = _sanitize_persona_meta(persona_meta)

        with self._connect() as conn:
            with self._write_tx(conn):
                ok, err = self._upsert_node_locked(
                    conn,
                    node_id=clean_id,
                    ed25519_pub=verified["ed25519_pub"],
                    display_name=str(display_name or "").strip()[:80],
                    form_id=clean_form,
                    role_title=clean_role,
                    visual_preset=clean_preset,
                    persona_meta=clean_meta,
                    endpoints=clean_eps,
                    now=ts,
                )
                if not ok:
                    conn.execute("ROLLBACK")
                    return 403, {"error": err}

                # Prune expired rooms before allocating a code.
                conn.execute("DELETE FROM pairing_rooms WHERE expires_at <= ?", (ts - 30.0,))
                active_creator_rooms = conn.execute(
                    "SELECT COUNT(*) FROM pairing_rooms WHERE creator_node_id=? AND status='waiting_peer' AND expires_at > ?",
                    (clean_id, ts),
                ).fetchone()[0]
                if int(active_creator_rooms) >= MAX_ACTIVE_ROOMS_PER_CREATOR:
                    conn.execute("ROLLBACK")
                    return 429, {"error": "too many active pairing rooms for creator node"}

                chosen_code = explicit_code
                if chosen_code is not None:
                    existing_room = conn.execute(
                        "SELECT room_code, expires_at FROM pairing_rooms WHERE room_code=?",
                        (chosen_code,),
                    ).fetchone()
                    if existing_room is not None and float(existing_room["expires_at"]) > ts:
                        conn.execute("ROLLBACK")
                        return 409, {"error": "pairing room code already active; retry with a fresh code"}
                    if existing_room is not None:
                        conn.execute("DELETE FROM pairing_rooms WHERE room_code=?", (chosen_code,))
                else:
                    for _ in range(16):
                        candidate = e2ee.generate_room_code(fmt)
                        exists = conn.execute(
                            "SELECT 1 FROM pairing_rooms WHERE room_code=? AND expires_at > ?",
                            (candidate, ts),
                        ).fetchone()
                        if not exists:
                            chosen_code = candidate
                            conn.execute("DELETE FROM pairing_rooms WHERE room_code=?", (chosen_code,))
                            break
                    if chosen_code is None:
                        conn.execute("ROLLBACK")
                        return 503, {"error": "unable to allocate unique pairing code"}

                conn.execute(
                    """
                    INSERT INTO pairing_rooms(
                        room_code, code_format, status,
                        creator_node_id, creator_ed25519_pub, creator_x25519_pub,
                        creator_offer_sig, creator_offer_expires,
                        creator_display_name, creator_form,
                        creator_role_title, creator_visual_preset, creator_persona_meta_json,
                        creator_endpoints_json,
                        creator_confirmed, failed_attempts, created_at, expires_at, updated_at
                    ) VALUES (?, ?, 'waiting_peer', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                    """,
                    (
                        chosen_code,
                        fmt,
                        clean_id,
                        verified["ed25519_pub"],
                        verified["x25519_pub"],
                        verified["signature"],
                        _encode_offer_expires(offer_expires_at),
                        str(display_name or "").strip()[:80] or clean_id,
                        clean_form,
                        clean_role,
                        clean_preset,
                        json.dumps(clean_meta, ensure_ascii=False),
                        json.dumps(clean_eps, ensure_ascii=False),
                        ts,
                        expires_epoch,
                        ts,
                    ),
                )

        return 200, {
            "ok": True,
            "code": chosen_code,
            "code_format": fmt,
            "status": "waiting_peer",
            "node_id": clean_id,
            "expires_at": _iso_utc(expires_epoch),
            "expires_epoch": int(expires_epoch),
            "ttl_seconds": max(1, int(round(expires_epoch - ts))),
        }

    def _check_pair_rate_limit(self, client_key: str, node_id: str = "", *, now: float) -> bool:
        """Check both per-(IP, node) strict limit and IP-wide anti-rotation limit."""
        if not client_key:
            return True
        if node_id:
            if not self._check_rate_limit(f"{client_key}|{node_id}", now=now):
                return False
            # Also enforce IP-wide cap (3x per-node cap, >=12) against key-rotating brute force from one IP.
            ip_limit = max(self.rate_limit_max * 3, 12)
            with self._lock:
                self._prune_rate_locked(now)
                hits = self._rate_failures.get(client_key)
                if hits is not None and len(hits) >= ip_limit:
                    return False
            return True
        return self._check_rate_limit(client_key, now=now)

    def _record_pair_rate_failure(self, client_key: str, node_id: str = "", *, now: float) -> None:
        if not client_key:
            return
        self._record_rate_failure(client_key, now=now)
        if node_id:
            self._record_rate_failure(f"{client_key}|{node_id}", now=now)

    def join_pairing_room(
        self,
        *,
        code: str,
        joiner_node_id: str,
        joiner_ed25519_pub: str,
        joiner_x25519_pub: str,
        offer_signature: str,
        offer_expires_at: Any,
        display_name: str = "",
        form_id: str = "traveler",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        endpoints: Any = None,
        client_key: str = "unknown",
        now: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        clean_id = _sanitize_node_id(joiner_node_id)
        if not self._check_pair_rate_limit(client_key, clean_id, now=ts):
            return 429, {"error": "too many failed pairing attempts; rate limited"}

        if not clean_id:
            return 400, {"error": "invalid node_id"}
        try:
            norm_code = e2ee.normalize_room_code(str(code or ""))
        except e2ee.E2EEError as exc:
            self._record_pair_rate_failure(client_key, clean_id, now=ts)
            return 400, {"error": str(exc)}
        if not e2ee.is_valid_room_code(norm_code):
            self._record_pair_rate_failure(client_key, clean_id, now=ts)
            return 400, {"error": "invalid pairing code format"}

        try:
            verified = e2ee.verify_signed_key_offer(
                {
                    "node_id": clean_id,
                    "room_code": norm_code,
                    "ed25519_pub": joiner_ed25519_pub,
                    "x25519_pub": joiner_x25519_pub,
                    "expires_at": offer_expires_at,
                    "signature": offer_signature,
                },
                expected_room_code=norm_code,
                expected_node_id=clean_id,
                expected_ed25519_pub=joiner_ed25519_pub,
                now=ts,
            )
        except e2ee.E2EEError as exc:
            return 400, {"error": f"invalid joiner key offer: {exc}"}

        try:
            clean_eps = _sanitize_endpoints(endpoints, strict=True)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        clean_form = _sanitize_form_id(form_id, default="traveler")
        clean_role = _sanitize_role_title(role_title)
        clean_preset = _sanitize_visual_preset(visual_preset, fallback="")
        clean_meta = _sanitize_persona_meta(persona_meta)

        with self._connect() as conn:
            with self._write_tx(conn):
                ok, err = self._upsert_node_locked(
                    conn,
                    node_id=clean_id,
                    ed25519_pub=verified["ed25519_pub"],
                    display_name=str(display_name or "").strip()[:80],
                    form_id=clean_form,
                    role_title=clean_role,
                    visual_preset=clean_preset,
                    persona_meta=clean_meta,
                    endpoints=clean_eps,
                    now=ts,
                )
                if not ok:
                    conn.execute("ROLLBACK")
                    return 403, {"error": err}

                row = conn.execute("SELECT * FROM pairing_rooms WHERE room_code=?", (norm_code,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    self._record_pair_rate_failure(client_key, clean_id, now=ts)
                    return 404, {"error": "pairing room not found"}
                if float(row["expires_at"]) <= ts:
                    conn.execute("UPDATE pairing_rooms SET status='expired', updated_at=? WHERE room_code=?", (ts, norm_code))
                    conn.execute("COMMIT")
                    self._record_pair_rate_failure(client_key, clean_id, now=ts)
                    return 410, {"error": "pairing room expired"}
                if row["status"] != "waiting_peer" or row["joiner_node_id"]:
                    conn.execute("ROLLBACK")
                    self._record_pair_rate_failure(client_key, clean_id, now=ts)
                    return 409, {"error": "pairing room already claimed (single-use)"}
                if row["creator_node_id"] == clean_id or hmac.compare_digest(
                    str(row["creator_ed25519_pub"]).lower(), verified["ed25519_pub"]
                ):
                    conn.execute("ROLLBACK")
                    self._record_pair_rate_failure(client_key, clean_id, now=ts)
                    return 400, {"error": "cannot pair a node with itself"}

                sas = e2ee.compute_sas_fingerprint(
                    row["creator_ed25519_pub"],
                    verified["ed25519_pub"],
                    row["creator_x25519_pub"],
                    verified["x25519_pub"],
                )
                conn.execute(
                    """
                    UPDATE pairing_rooms
                    SET status='peer_joined',
                        joiner_node_id=?,
                        joiner_ed25519_pub=?,
                        joiner_x25519_pub=?,
                        joiner_offer_sig=?,
                        joiner_offer_expires=?,
                        joiner_display_name=?,
                        joiner_form=?,
                        joiner_role_title=?,
                        joiner_visual_preset=?,
                        joiner_persona_meta_json=?,
                        joiner_endpoints_json=?,
                        sas_fingerprint=?,
                        updated_at=?
                    WHERE room_code=?
                    """,
                    (
                        clean_id,
                        verified["ed25519_pub"],
                        verified["x25519_pub"],
                        verified["signature"],
                        _encode_offer_expires(offer_expires_at),
                        str(display_name or "").strip()[:80] or clean_id,
                        clean_form,
                        clean_role,
                        clean_preset,
                        json.dumps(clean_meta, ensure_ascii=False),
                        json.dumps(clean_eps, ensure_ascii=False),
                        sas,
                        ts,
                        norm_code,
                    ),
                )

            try:
                creator_eps = json.loads(row["creator_endpoints_json"] or "[]")
            except ValueError:
                creator_eps = []
            row_keys = set(row.keys())
            creator_info = {
                "node_id": row["creator_node_id"],
                "display_name": row["creator_display_name"],
                "form": row["creator_form"],
                "role_title": row["creator_role_title"] if "creator_role_title" in row_keys else "",
                "visual_preset": row["creator_visual_preset"] if "creator_visual_preset" in row_keys else "",
                "persona_meta": _load_persona_meta_json(row["creator_persona_meta_json"]) if "creator_persona_meta_json" in row_keys else {},
                "ed25519_pub": row["creator_ed25519_pub"],
                "x25519_pub": row["creator_x25519_pub"],
                "offer_signature": row["creator_offer_sig"],
                "offer_expires_at": _load_offer_expires(row["creator_offer_expires"]),
                "endpoints": creator_eps,
            }
            return 200, {
                "ok": True,
                "code": norm_code,
                "status": "peer_joined",
                "sas_fingerprint": sas,
                "creator_confirmed": bool(row["creator_confirmed"]),
                "joiner_confirmed": False,
                "peer": creator_info,
                "creator": creator_info,
                "expires_at": _iso_utc(float(row["expires_at"])),
            }

    def _peer_view_for_caller(self, row: sqlite3.Row, caller_role: str) -> dict[str, Any] | None:
        row_keys = set(row.keys())
        if caller_role == "creator":
            if not row["joiner_node_id"]:
                return None
            try:
                eps = json.loads(row["joiner_endpoints_json"] or "[]")
            except ValueError:
                eps = []
            return {
                "node_id": row["joiner_node_id"],
                "display_name": row["joiner_display_name"],
                "form": row["joiner_form"],
                "role_title": row["joiner_role_title"] if "joiner_role_title" in row_keys else "",
                "visual_preset": row["joiner_visual_preset"] if "joiner_visual_preset" in row_keys else "",
                "persona_meta": _load_persona_meta_json(row["joiner_persona_meta_json"]) if "joiner_persona_meta_json" in row_keys else {},
                "ed25519_pub": row["joiner_ed25519_pub"],
                "x25519_pub": row["joiner_x25519_pub"],
                "offer_signature": row["joiner_offer_sig"],
                "offer_expires_at": _load_offer_expires(row["joiner_offer_expires"]),
                "endpoints": eps,
            }
        try:
            eps = json.loads(row["creator_endpoints_json"] or "[]")
        except ValueError:
            eps = []
        return {
            "node_id": row["creator_node_id"],
            "display_name": row["creator_display_name"],
            "form": row["creator_form"],
            "role_title": row["creator_role_title"] if "creator_role_title" in row_keys else "",
            "visual_preset": row["creator_visual_preset"] if "creator_visual_preset" in row_keys else "",
            "persona_meta": _load_persona_meta_json(row["creator_persona_meta_json"]) if "creator_persona_meta_json" in row_keys else {},
            "ed25519_pub": row["creator_ed25519_pub"],
            "x25519_pub": row["creator_x25519_pub"],
            "offer_signature": row["creator_offer_sig"],
            "offer_expires_at": _load_offer_expires(row["creator_offer_expires"]),
            "endpoints": eps,
        }

    def _identify_participant(self, row: sqlite3.Row, node_id: str, pub_hex: str) -> str | None:
        clean_id = node_id.strip().lower()
        clean_pub = pub_hex.strip().lower()
        if clean_id == row["creator_node_id"] and hmac.compare_digest(
            str(row["creator_ed25519_pub"]).lower(), clean_pub
        ):
            return "creator"
        if row["joiner_node_id"] and clean_id == row["joiner_node_id"] and hmac.compare_digest(
            str(row["joiner_ed25519_pub"] or "").lower(), clean_pub
        ):
            return "joiner"
        return None

    def _record_room_probe_failure(
        self,
        conn: sqlite3.Connection,
        norm_code: str,
        *,
        ts: float,
    ) -> bool:
        """Increment persisted room failed_attempts; destroy waiting room if threshold reached."""
        threshold = max(5, int(self.rate_limit_max))
        with self._write_tx(conn):
            row = conn.execute(
                "SELECT status, failed_attempts FROM pairing_rooms WHERE room_code=?",
                (norm_code,),
            ).fetchone()
            if row is None:
                return False
            next_fails = int(row["failed_attempts"] or 0) + 1
            if row["status"] == "waiting_peer" and next_fails >= threshold:
                conn.execute("DELETE FROM pairing_rooms WHERE room_code=?", (norm_code,))
                return True
            conn.execute(
                "UPDATE pairing_rooms SET failed_attempts=?, updated_at=? WHERE room_code=?",
                (next_fails, ts, norm_code),
            )
            return False

    def get_pairing_status(
        self,
        *,
        code: str,
        caller_node_id: str,
        caller_ed25519_pub: str,
        client_key: str = "",
        now: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        clean_caller = str(caller_node_id or "").strip().lower()
        try:
            norm_code = e2ee.normalize_room_code(str(code or ""))
        except e2ee.E2EEError as exc:
            if not self._check_pair_rate_limit(client_key, clean_caller, now=ts):
                return 429, {"error": "too many failed pairing attempts; rate limited"}
            self._record_pair_rate_failure(client_key, clean_caller, now=ts)
            return 400, {"error": str(exc)}
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM pairing_rooms WHERE room_code=?", (norm_code,)).fetchone()
            role = (
                self._identify_participant(row, caller_node_id, caller_ed25519_pub)
                if row is not None
                else None
            )
            if row is None or role is None:
                # SEC-P0-02: Anti-enumeration uniform status + message for missing or unauthorized room,
                # checked per (IP, node) + IP-wide without locking out authenticated room members.
                if not self._check_pair_rate_limit(client_key, clean_caller, now=ts):
                    return 429, {"error": "too many failed pairing attempts; rate limited"}
                self._record_pair_rate_failure(client_key, clean_caller, now=ts)
                if row is not None:
                    self._record_room_probe_failure(conn, norm_code, ts=ts)
                return 403, {"error": UNIFIED_PAIR_ERROR_MSG}
            expired = float(row["expires_at"]) <= ts and row["status"] != "confirmed"
            status = "expired" if expired else row["status"]
            if expired and row["status"] != "expired":
                with self._write_tx(conn):
                    conn.execute("UPDATE pairing_rooms SET status='expired', updated_at=? WHERE room_code=?", (ts, norm_code))
            peer = self._peer_view_for_caller(row, role)
            return 200, {
                "ok": True,
                "code": norm_code,
                "role": role,
                "status": status,
                "sas_fingerprint": row["sas_fingerprint"],
                "creator_confirmed": bool(row["creator_confirmed"]),
                "joiner_confirmed": bool(row["joiner_confirmed"]),
                "peer": peer,
                "expires_at": _iso_utc(float(row["expires_at"])),
            }

    def confirm_pairing_room(
        self,
        *,
        code: str,
        caller_node_id: str,
        caller_ed25519_pub: str,
        sas_fingerprint: str | None = None,
        client_key: str = "",
        now: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        clean_caller = str(caller_node_id or "").strip().lower()
        try:
            norm_code = e2ee.normalize_room_code(str(code or ""))
        except e2ee.E2EEError as exc:
            if not self._check_pair_rate_limit(client_key, clean_caller, now=ts):
                return 429, {"error": "too many failed pairing attempts; rate limited"}
            self._record_pair_rate_failure(client_key, clean_caller, now=ts)
            return 400, {"error": str(exc)}
        with self._connect() as conn:
            with self._write_tx(conn):
                row = conn.execute("SELECT * FROM pairing_rooms WHERE room_code=?", (norm_code,)).fetchone()
                role = (
                    self._identify_participant(row, caller_node_id, caller_ed25519_pub)
                    if row is not None
                    else None
                )
                if row is None or role is None:
                    # SEC-P0-02: Anti-enumeration uniform status + message, plus IP + room failure tracking.
                    if not self._check_pair_rate_limit(client_key, clean_caller, now=ts):
                        conn.execute("ROLLBACK")
                        return 429, {"error": "too many failed pairing attempts; rate limited"}
                    self._record_pair_rate_failure(client_key, clean_caller, now=ts)
                    if row is not None:
                        next_fails = int(row["failed_attempts"] or 0) + 1
                        threshold = max(5, int(self.rate_limit_max))
                        if row["status"] == "waiting_peer" and next_fails >= threshold:
                            conn.execute("DELETE FROM pairing_rooms WHERE room_code=?", (norm_code,))
                        else:
                            conn.execute(
                                "UPDATE pairing_rooms SET failed_attempts=?, updated_at=? WHERE room_code=?",
                                (next_fails, ts, norm_code),
                            )
                        conn.execute("COMMIT")
                    else:
                        conn.execute("ROLLBACK")
                    return 403, {"error": UNIFIED_PAIR_ERROR_MSG}
                if float(row["expires_at"]) <= ts and row["status"] != "confirmed":
                    conn.execute("UPDATE pairing_rooms SET status='expired', updated_at=? WHERE room_code=?", (ts, norm_code))
                    conn.execute("COMMIT")
                    return 410, {"error": "pairing room expired"}
                if not row["joiner_node_id"] or row["status"] == "waiting_peer":
                    conn.execute("ROLLBACK")
                    return 409, {"error": "cannot confirm before a peer has joined"}
                if sas_fingerprint and row["sas_fingerprint"] and str(sas_fingerprint).strip() != str(row["sas_fingerprint"]):
                    conn.execute("ROLLBACK")
                    return 409, {"error": "SAS fingerprint mismatch"}

                c_conf = 1 if (role == "creator" or row["creator_confirmed"]) else 0
                j_conf = 1 if (role == "joiner" or row["joiner_confirmed"]) else 0
                new_status = "confirmed" if (c_conf and j_conf) else "peer_joined"
                conn.execute(
                    """
                    UPDATE pairing_rooms
                    SET creator_confirmed=?, joiner_confirmed=?, status=?, updated_at=?
                    WHERE room_code=?
                    """,
                    (c_conf, j_conf, new_status, ts, norm_code),
                )
                # Record paired link once either/both confirm so peers can resolve endpoints.
                node_a, node_b = sorted((str(row["creator_node_id"]), str(row["joiner_node_id"])))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO paired_links(node_a, node_b, sas_fingerprint, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (node_a, node_b, str(row["sas_fingerprint"] or ""), ts),
                )
                updated = conn.execute("SELECT * FROM pairing_rooms WHERE room_code=?", (norm_code,)).fetchone()

            assert updated is not None
            peer = self._peer_view_for_caller(updated, role)
            return 200, {
                "ok": True,
                "code": norm_code,
                "role": role,
                "status": updated["status"],
                "sas_fingerprint": updated["sas_fingerprint"],
                "creator_confirmed": bool(updated["creator_confirmed"]),
                "joiner_confirmed": bool(updated["joiner_confirmed"]),
                "peer": peer,
                "expires_at": _iso_utc(float(updated["expires_at"])),
            }

    def resolve_node(
        self,
        *,
        caller_node_id: str,
        caller_ed25519_pub: str,
        target_node_id: str,
        expected_ed25519_pub: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_caller = _sanitize_node_id(caller_node_id)
        clean_target = _sanitize_node_id(target_node_id)
        if not clean_caller or not clean_target:
            return 400, {"error": "invalid node_id"}
        with self._connect() as conn:
            if not self._assert_node_key_binding(conn, clean_caller, caller_ed25519_pub):
                return 403, {"error": "caller identity key mismatch"}
            row = conn.execute("SELECT * FROM rendezvous_nodes WHERE node_id=?", (clean_target,)).fetchone()
            if row is None:
                return 404, {"error": "target node not registered"}
            authorized = clean_caller == clean_target
            if not authorized:
                a, b = sorted((clean_caller, clean_target))
                link = conn.execute(
                    "SELECT 1 FROM paired_links WHERE node_a=? AND node_b=?",
                    (a, b),
                ).fetchone()
                if link is not None:
                    authorized = True
                elif expected_ed25519_pub and hmac.compare_digest(
                    str(row["ed25519_pub"]).lower(), str(expected_ed25519_pub).strip().lower()
                ):
                    authorized = True
            if not authorized:
                return 403, {"error": "forbidden: target node is not paired with caller"}
            try:
                eps = json.loads(row["endpoints_json"] or "[]")
            except ValueError:
                eps = []
            row_keys = set(row.keys())
            return 200, {
                "ok": True,
                "node_id": row["node_id"],
                "ed25519_pub": row["ed25519_pub"],
                "display_name": row["display_name"],
                "form_id": row["form_id"],
                "role_title": row["role_title"] if "role_title" in row_keys else "",
                "visual_preset": row["visual_preset"] if "visual_preset" in row_keys else "",
                "persona_meta": _load_persona_meta_json(row["persona_meta_json"]) if "persona_meta_json" in row_keys else {},
                "endpoints": eps,
                "updated_at": _iso_utc(float(row["updated_at"])),
            }

    def enqueue_blind_message(
        self,
        *,
        from_node_id: str,
        from_ed25519_pub: str,
        to_node_id: str,
        envelope: Any,
        request_signature: str,
        ttl_seconds: int = DEFAULT_MAILBOX_TTL_SECONDS,
        now: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_from = _sanitize_node_id(from_node_id)
        clean_to = _sanitize_node_id(to_node_id)
        if not clean_from or not clean_to:
            return 400, {"error": "invalid from_node_id or to_node_id"}
        try:
            ttl_val = _parse_int_strict(ttl_seconds, field="ttl_seconds")
        except ValueError:
            return 400, {"error": "invalid ttl_seconds"}
        ttl = max(MIN_MAILBOX_TTL_SECONDS, min(ttl_val, MAX_MAILBOX_TTL_SECONDS))
        if not isinstance(envelope, dict):
            return 400, {"error": "envelope must be a JSON object"}

        # Server verifies ONLY envelope metadata, size cap, and TTL — NEVER decrypts!
        env_from = str(envelope.get("from_node") or "").strip().lower()
        env_to = str(envelope.get("to_node") or "").strip().lower()
        msg_id = str(envelope.get("msg_id") or "").strip()
        nonce = envelope.get("nonce")
        ciphertext = envelope.get("ciphertext")
        if env_from != clean_from or env_to != clean_to:
            return 400, {"error": "envelope routing fields must match authenticated sender and recipient"}
        if not msg_id or len(msg_id) > 128 or not msg_id.isprintable():
            return 400, {"error": "invalid envelope msg_id"}
        if not isinstance(nonce, str) or not nonce or not isinstance(ciphertext, str) or not ciphertext:
            return 400, {"error": "blind relay envelope requires opaque nonce and ciphertext strings"}

        encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_BLIND_ENVELOPE_BYTES:
            return 413, {"error": "blind relay envelope exceeds size limit"}

        ts = time.time() if now is None else float(now)
        expires_at = ts + ttl

        with self._connect() as conn:
            with self._write_tx(conn):
                if not self._assert_node_key_binding(conn, clean_from, from_ed25519_pub):
                    conn.execute("ROLLBACK")
                    return 403, {"error": "sender identity key mismatch"}
                conn.execute("DELETE FROM blind_mailboxes WHERE expires_at <= ?", (ts,))
                pending = conn.execute(
                    "SELECT COUNT(*) FROM blind_mailboxes WHERE to_node_id=? AND delivered=0 AND expires_at > ?",
                    (clean_to, ts),
                ).fetchone()[0]
                if int(pending) >= MAX_QUEUE_PER_NODE:
                    conn.execute("ROLLBACK")
                    return 503, {"error": "recipient blind mailbox queue full"}
                dup = conn.execute("SELECT 1 FROM blind_mailboxes WHERE msg_id=?", (msg_id,)).fetchone()
                if dup is not None:
                    conn.execute("ROLLBACK")
                    return 409, {"error": "duplicate msg_id rejected"}
                conn.execute(
                    """
                    INSERT INTO blind_mailboxes(
                        msg_id, to_node_id, from_node_id, from_ed25519_pub,
                        envelope_json, signature, size_bytes, created_at, expires_at, delivered
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        msg_id,
                        clean_to,
                        clean_from,
                        from_ed25519_pub.lower(),
                        encoded.decode("utf-8"),
                        request_signature.lower(),
                        len(encoded),
                        ts,
                        expires_at,
                    ),
                )

        self._notify_mailbox(clean_to)
        return 200, {
            "ok": True,
            "accepted": True,
            "queued": True,
            "msg_id": msg_id,
            "to_node_id": clean_to,
            "size_bytes": len(encoded),
            "expires_at": _iso_utc(expires_at),
        }

    def _claim_blind_messages(
        self,
        *,
        node_id: str,
        ed25519_pub: str,
        max_items: int,
        now: float,
    ) -> tuple[int, list[dict[str, Any]] | str]:
        with self._connect() as conn:
            # SEC-P0-08: Require registered node identity key binding before touching mailbox
            # (prevents anonymous theft/deletion of unregistered mailboxes) and avoid write lock on empty polls!
            if not self._assert_node_key_binding(conn, node_id, ed25519_pub, require_registered=True):
                return 403, "recipient node unregistered or identity key mismatch"
            has_any = conn.execute(
                """
                SELECT 1 FROM blind_mailboxes
                WHERE to_node_id=? AND delivered=0 AND expires_at > ?
                LIMIT 1
                """,
                (node_id, now),
            ).fetchone()
            if has_any is None:
                return 200, []

            with self._write_tx(conn):
                if not self._assert_node_key_binding(conn, node_id, ed25519_pub, require_registered=True):
                    conn.execute("ROLLBACK")
                    return 403, "recipient node unregistered or identity key mismatch"
                conn.execute("DELETE FROM blind_mailboxes WHERE expires_at <= ?", (now,))
                rows = conn.execute(
                    """
                    SELECT msg_id, from_node_id, from_ed25519_pub, envelope_json, created_at, expires_at
                    FROM blind_mailboxes
                    WHERE to_node_id=? AND delivered=0 AND expires_at > ?
                    ORDER BY created_at ASC
                    LIMIT ?
                    """,
                    (node_id, now, max_items),
                ).fetchall()
                messages: list[dict[str, Any]] = []
                for row in rows:
                    conn.execute("DELETE FROM blind_mailboxes WHERE msg_id=?", (row["msg_id"],))
                    try:
                        env = json.loads(row["envelope_json"])
                    except ValueError:
                        continue
                    messages.append({
                        "msg_id": row["msg_id"],
                        "from_node_id": row["from_node_id"],
                        "from_ed25519_pub": row["from_ed25519_pub"],
                        "envelope": env,
                        "created_at": _iso_utc(float(row["created_at"])),
                        "expires_at": _iso_utc(float(row["expires_at"])),
                    })
                return 200, messages

    def poll_blind_mailbox(
        self,
        *,
        node_id: str,
        ed25519_pub: str,
        wait_seconds: float = 0.0,
        max_items: int = 16,
    ) -> tuple[int, dict[str, Any]]:
        clean_id = _sanitize_node_id(node_id)
        if not clean_id:
            return 400, {"error": "invalid node_id"}
        try:
            wait_s = max(0.0, min(_parse_float_strict(0.0 if wait_seconds is None else wait_seconds, field="wait_seconds"), MAX_WAIT_SECONDS))
            limit = max(1, min(_parse_int_strict(16 if max_items is None else max_items, field="max_items"), 64))
        except ValueError:
            return 400, {"error": "invalid wait or max_items"}

        status, result = self._claim_blind_messages(
            node_id=clean_id, ed25519_pub=ed25519_pub, max_items=limit, now=time.time()
        )
        if status != 200:
            return status, {"error": str(result)}
        assert isinstance(result, list)
        if result or wait_s <= 0:
            return 200, {
                "ok": True,
                "node_id": clean_id,
                "messages": result,
                "server_time": int(time.time()),
            }

        deadline = time.monotonic() + wait_s
        cond = self._mailbox_condition(clean_id)
        while not self._shutdown:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            with cond:
                cond.wait(timeout=min(remaining, 0.5))
            status, result = self._claim_blind_messages(
                node_id=clean_id, ed25519_pub=ed25519_pub, max_items=limit, now=time.time()
            )
            if status != 200:
                return status, {"error": str(result)}
            assert isinstance(result, list)
            if result:
                return 200, {
                    "ok": True,
                    "node_id": clean_id,
                    "messages": result,
                    "server_time": int(time.time()),
                }

        return 200, {
            "ok": True,
            "node_id": clean_id,
            "messages": [],
            "server_time": int(time.time()),
        }

    def registered_nodes_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM rendezvous_nodes").fetchone()
            return int(row[0]) if row else 0


@dataclass
class _PendingReply:
    node_id: str
    event: threading.Event = field(default_factory=threading.Event)
    status: int = 504
    body: dict = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class _NodeSlot:
    node_id: str
    secret: str
    webhook_secret: str
    scopes: tuple[str, ...]
    queue: deque[dict] = field(default_factory=deque)
    last_seen: float = 0.0
    cond: threading.Condition = field(default_factory=threading.Condition)


class EdgeHub:
    """OAuth 2.1 + Outbound-Only Tunnel broker + SQLite-backed Rendezvous & E2EE Blind Relay."""

    def __init__(
        self,
        *,
        public_base_url: str = "https://edge.avalon.invalid",
        signing_secret: str | None = None,
        token_ttl: int = DEFAULT_TOKEN_TTL_SECONDS,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        state_dir: str | Path | None = None,
        pair_rate_limit_max: int = DEFAULT_PAIR_RATE_LIMIT_MAX,
        pair_rate_limit_window: float = DEFAULT_PAIR_RATE_LIMIT_WINDOW,
    ):
        self.public_base_url = public_base_url.rstrip("/")
        self.signing_secret = (signing_secret or secrets.token_urlsafe(32)).encode("utf-8")
        self.token_ttl = max(30, int(token_ttl))
        self.request_timeout = max(0.2, float(request_timeout))
        self.state_dir = Path(state_dir) if state_dir is not None else None

        db_target: str | Path = (self.state_dir / "edge_relay.sqlite") if self.state_dir is not None else ":memory:"
        self.rendezvous = RendezvousStore(
            db_target,
            rate_limit_max=pair_rate_limit_max,
            rate_limit_window=pair_rate_limit_window,
        )

        self._lock = threading.Lock()
        self._nodes: dict[str, _NodeSlot] = {}
        self._oauth_clients: dict[str, dict] = {}
        self._auth_codes: dict[str, dict] = {}
        self._waiters: dict[str, _PendingReply] = {}
        self.nonce_cache = e2ee.RequestNonceCache()
        self._shutdown = False

    def close(self) -> None:
        self.shutdown_waiters()
        self.rendezvous.close()

    def register_node(
        self,
        node_id: str,
        secret: str,
        *,
        webhook_secret: str | None = None,
        scopes: tuple[str, ...] = ("mcp:read", "mcp:tools", "roundtable:read", "handoff:read"),
    ) -> None:
        if not node_id or not secret:
            raise ValueError("node_id and secret are required")
        with self._lock:
            self._nodes[node_id] = _NodeSlot(
                node_id=node_id,
                secret=secret,
                webhook_secret=webhook_secret or secret,
                scopes=tuple(dict.fromkeys(scopes)),
            )

    def register_oauth_client(
        self,
        client_id: str,
        *,
        node_id: str,
        client_secret: str | None = None,
        redirect_uris: tuple[str, ...] = (),
        scopes: tuple[str, ...] = ("mcp:read", "mcp:tools"),
        allow_client_credentials: bool = True,
    ) -> None:
        if not client_id or not node_id:
            raise ValueError("client_id and node_id are required")
        with self._lock:
            if node_id not in self._nodes:
                raise ValueError(f"unknown node_id: {node_id}")
            self._oauth_clients[client_id] = {
                "client_id": client_id,
                "client_secret": client_secret,
                "node_id": node_id,
                "redirect_uris": tuple(redirect_uris),
                "scopes": tuple(dict.fromkeys(scopes)),
                "allow_client_credentials": bool(allow_client_credentials),
            }

    def issue_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str = "S256",
        scope: str = "mcp:read",
        subject: str = "remote-user",
    ) -> str:
        if code_challenge_method != "S256":
            raise ValueError("OAuth 2.1 requires PKCE code_challenge_method=S256")
        if not code_challenge or len(code_challenge) < 32:
            raise ValueError("invalid PKCE code_challenge")
        with self._lock:
            client = self._oauth_clients.get(client_id)
            if not client:
                raise ValueError("unknown client_id")
            if client["redirect_uris"] and redirect_uri not in client["redirect_uris"]:
                raise ValueError("redirect_uri not registered for client")
            requested = [s for s in scope.split() if s] or ["mcp:read"]
            allowed = set(client["scopes"])
            if not set(requested).issubset(allowed):
                raise ValueError("requested scope exceeds client authorization")
            code = secrets.token_urlsafe(32)
            self._auth_codes[code] = {
                "client_id": client_id,
                "node_id": client["node_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "scopes": tuple(requested),
                "subject": subject,
                "expires_at": time.time() + DEFAULT_CODE_TTL_SECONDS,
            }
            return code

    def sign_access_token(self, *, sub: str, node_id: str, scopes: tuple[str, ...], client_id: str) -> dict:
        now = int(time.time())
        claims = {
            "iss": self.public_base_url,
            "aud": f"{self.public_base_url}/mcp",
            "sub": sub,
            "client_id": client_id,
            "node_id": node_id,
            "scope": " ".join(scopes),
            "iat": now,
            "exp": now + self.token_ttl,
            "jti": secrets.token_hex(12),
        }
        payload = _b64url_encode(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        sig = _b64url_encode(hmac.new(self.signing_secret, payload.encode("ascii"), hashlib.sha256).digest())
        return {
            "access_token": f"ave.{payload}.{sig}",
            "token_type": "Bearer",
            "expires_in": self.token_ttl,
            "scope": claims["scope"],
        }

    def verify_access_token(self, token: str) -> dict | None:
        if not isinstance(token, str) or not token.startswith("ave."):
            return None
        parts = token.split(".")
        if len(parts) != 3:
            return None
        _, payload_b64, sig_b64 = parts
        expected_sig = _b64url_encode(
            hmac.new(self.signing_secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(expected_sig, sig_b64):
            return None
        try:
            claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(claims, dict):
            return None
        try:
            exp_val = _parse_int_strict(claims.get("exp", 0), field="exp")
        except ValueError:
            return None
        if exp_val <= int(time.time()):
            return None
        with self._lock:
            if claims.get("node_id") not in self._nodes:
                return None
        return claims

    def exchange_token(self, params: dict[str, str], basic_auth: tuple[str, str] | None = None) -> tuple[int, dict]:
        grant_type = params.get("grant_type", "")
        client_id = params.get("client_id") or (basic_auth[0] if basic_auth else "")
        client_secret = params.get("client_secret") or (basic_auth[1] if basic_auth else "")

        if grant_type == "authorization_code":
            code = params.get("code", "")
            verifier = params.get("code_verifier", "")
            redirect_uri = params.get("redirect_uri", "")
            if not code or not verifier or not client_id:
                return 400, {"error": "invalid_request", "error_description": "code, code_verifier and client_id required"}
            with self._lock:
                record = self._auth_codes.pop(code, None)
                client = self._oauth_clients.get(client_id)
            if not record or not client or record["client_id"] != client_id:
                return 400, {"error": "invalid_grant", "error_description": "authorization code invalid or already used"}
            if record["expires_at"] < time.time():
                return 400, {"error": "invalid_grant", "error_description": "authorization code expired"}
            if record["redirect_uri"] != redirect_uri:
                return 400, {"error": "invalid_grant", "error_description": "redirect_uri mismatch"}
            if client["client_secret"] and not hmac.compare_digest(client["client_secret"], client_secret or ""):
                return 401, {"error": "invalid_client", "error_description": "client authentication failed"}
            computed = pkce_s256_challenge(verifier)
            if not hmac.compare_digest(computed, record["code_challenge"]):
                return 400, {"error": "invalid_grant", "error_description": "PKCE S256 verification failed"}
            return 200, self.sign_access_token(
                sub=record["subject"],
                node_id=record["node_id"],
                scopes=record["scopes"],
                client_id=client_id,
            )

        if grant_type == "client_credentials":
            if not client_id or not client_secret:
                return 401, {"error": "invalid_client", "error_description": "client credentials required"}
            with self._lock:
                client = self._oauth_clients.get(client_id)
            if (
                not client
                or not client["allow_client_credentials"]
                or not client["client_secret"]
                or not hmac.compare_digest(client["client_secret"], client_secret)
            ):
                return 401, {"error": "invalid_client", "error_description": "invalid client credentials"}
            raw_scope = params.get("scope", "").strip()
            requested = tuple(s for s in raw_scope.split() if s) if raw_scope else client["scopes"]
            if not set(requested).issubset(set(client["scopes"])):
                return 400, {"error": "invalid_scope", "error_description": "requested scope exceeds grant"}
            return 200, self.sign_access_token(
                sub=f"client:{client_id}",
                node_id=client["node_id"],
                scopes=requested,
                client_id=client_id,
            )

        return 400, {"error": "unsupported_grant_type", "error_description": f"unsupported grant_type: {grant_type}"}

    def protected_resource_metadata(self, base_url: str | None = None) -> dict:
        origin = (base_url or self.public_base_url).rstrip("/")
        return {
            "resource": f"{origin}/mcp",
            "authorization_servers": [origin],
            "bearer_methods_supported": ["header"],
            "scopes_supported": list(SUPPORTED_SCOPES),
        }

    def authorization_server_metadata(self, base_url: str | None = None) -> dict:
        origin = (base_url or self.public_base_url).rstrip("/")
        return {
            "issuer": origin,
            "authorization_endpoint": f"{origin}/oauth/authorize",
            "token_endpoint": f"{origin}/oauth/token",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "client_credentials"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic", "none"],
            "scopes_supported": list(SUPPORTED_SCOPES),
        }

    def get_node(self, node_id: str | None) -> _NodeSlot | None:
        with self._lock:
            if node_id:
                return self._nodes.get(node_id)
            if len(self._nodes) == 1:
                return next(iter(self._nodes.values()))
            return None

    def enqueue_and_wait(self, node_id: str, envelope: dict, *, timeout: float | None = None) -> tuple[int, dict, dict]:
        slot = self.get_node(node_id)
        if not slot:
            return 404, {"error": "target node not registered"}, {}
        envelope_id = envelope["envelope_id"]
        waiter = _PendingReply(node_id=node_id)
        with self._lock:
            self._waiters[envelope_id] = waiter
        with slot.cond:
            if len(slot.queue) >= MAX_QUEUE_PER_NODE:
                with self._lock:
                    self._waiters.pop(envelope_id, None)
                return 503, {"error": "target node queue full"}, {}
            slot.queue.append(envelope)
            slot.cond.notify_all()
        wait_s = self.request_timeout if timeout is None else max(0.05, float(timeout))
        completed = waiter.event.wait(wait_s)
        with self._lock:
            self._waiters.pop(envelope_id, None)
        if not completed:
            req_id = envelope.get("payload", {}).get("id") if isinstance(envelope.get("payload"), dict) else None
            return (
                504,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32001, "message": "Local Avalon node unavailable or timed out"},
                },
                {},
            )
        return waiter.status, waiter.body, waiter.headers

    def enqueue_async(self, node_id: str, envelope: dict) -> tuple[bool, str]:
        slot = self.get_node(node_id)
        if not slot:
            return False, "target node not registered"
        with slot.cond:
            if len(slot.queue) >= MAX_QUEUE_PER_NODE:
                return False, "target node queue full"
            slot.queue.append(envelope)
            slot.cond.notify_all()
        return True, envelope["envelope_id"]

    def poll_node(self, node_id: str, *, wait_seconds: float = 0.0, max_items: int = 16) -> list[dict]:
        slot = self.get_node(node_id)
        if not slot:
            return []
        try:
            wait_s = max(0.0, min(_parse_float_strict(wait_seconds, field="wait_seconds"), MAX_WAIT_SECONDS))
        except ValueError:
            wait_s = 0.0
        try:
            limit = max(1, min(_parse_int_strict(max_items, field="max_items"), 64))
        except ValueError:
            limit = 16
        deadline = time.monotonic() + wait_s
        with slot.cond:
            slot.last_seen = time.time()
            while not slot.queue and not self._shutdown:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                slot.cond.wait(timeout=min(remaining, 0.5))
            slot.last_seen = time.time()
            items = []
            while slot.queue and len(items) < limit:
                items.append(slot.queue.popleft())
            return items

    def complete_reply(self, node_id: str, envelope_id: str, *, status: int, body: dict, headers: dict | None = None) -> bool:
        with self._lock:
            waiter = self._waiters.get(envelope_id)
            if not waiter or waiter.node_id != node_id:
                return False
            waiter.status = int(status)
            waiter.body = body if isinstance(body, dict) else {"result": body}
            waiter.headers = {
                str(k): str(v)
                for k, v in (headers or {}).items()
                if str(k).lower() in {"mcp-protocol-version", "mcp-session-id"}
            }
            waiter.event.set()
            return True

    def nodes_online(self, *, window_seconds: float = 60.0) -> int:
        cutoff = time.time() - window_seconds
        with self._lock:
            return sum(1 for slot in self._nodes.values() if slot.last_seen >= cutoff)

    def shutdown_waiters(self) -> None:
        self._shutdown = True
        self.rendezvous.shutdown_waiters()
        with self._lock:
            slots = list(self._nodes.values())
            waiters = list(self._waiters.values())
        for slot in slots:
            with slot.cond:
                slot.cond.notify_all()
        for waiter in waiters:
            waiter.event.set()


class EdgeRelayHandler(BaseHTTPRequestHandler):
    server_version = "AvalonEdgeRelay/3.5.1"
    timeout = 30

    def log_message(self, fmt, *args):
        pass

    def _base_url(self) -> str:
        if self.server.hub.public_base_url:
            return self.server.hub.public_base_url
        host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"
        return f"http://{host}"

    def _send_json(self, status: int, payload: dict, *, extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def _read_body(self) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length"})
            return None
        if not 0 <= length <= MAX_BODY_BYTES:
            self._send_json(413, {"error": "request body too large"})
            return None
        return self.rfile.read(length) if length else b""

    def _parse_basic_auth(self) -> tuple[str, str] | None:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Basic "):
            return None
        try:
            decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
            cid, csec = decoded.split(":", 1)
            return cid, csec
        except Exception:
            return None

    def _authenticate_node_hmac(self, method: str, path: str, body: bytes) -> _NodeSlot | None:
        node_id = self.headers.get("X-Avalon-Node", "").strip()
        ts = self.headers.get("X-Avalon-Timestamp", "").strip()
        sig = self.headers.get("X-Avalon-Signature", "").strip()
        slot = self.server.hub.get_node(node_id) if node_id else None
        if not slot or not verify_edge_signature(slot.secret, method, path, ts, body, sig):
            self._send_json(401, {"error": "edge node authentication failed"})
            return None
        return slot

    def _authenticate_rendezvous_ed25519(
        self,
        method: str,
        path: str,
        body: bytes,
        *,
        query: str = "",
        allow_query_auth: bool = False,
    ) -> tuple[str, str, str] | None:
        """Verify Ed25519 request signature from headers (or signed query params for GET status)."""
        node_id = self.headers.get("X-Avalon-Node", "").strip()
        pub_hex = self.headers.get("X-Avalon-PubKey", "").strip().lower()
        ts = self.headers.get("X-Avalon-Timestamp", "").strip()
        req_nonce = self.headers.get("X-Avalon-Nonce", "").strip()
        sig = self.headers.get("X-Avalon-Signature", "").strip().lower()
        signed_query = query

        if allow_query_auth and not (node_id and pub_hex and ts and sig) and query:
            qs = parse_qs(query, keep_blank_values=False)
            q_node = (qs.get("node_id") or [""])[0].strip()
            q_pub = (qs.get("pub_key") or qs.get("ed25519_pub") or [""])[0].strip().lower()
            q_ts = (qs.get("ts") or qs.get("timestamp") or [""])[0].strip()
            q_nonce = (qs.get("nonce") or [""])[0].strip()
            q_sig = (qs.get("sig") or qs.get("signature") or [""])[0].strip().lower()
            q_code = (qs.get("code") or [""])[0].strip()
            if q_node and q_pub and q_ts and q_sig and q_code:
                node_id, pub_hex, ts, req_nonce, sig = q_node, q_pub, q_ts, q_nonce, q_sig
                signed_query = f"code={q_code}"

        if not e2ee.verify_rendezvous_request(
            node_id=node_id,
            pub_hex=pub_hex,
            timestamp_str=ts,
            signature_hex=sig,
            method=method,
            path=path,
            body=body,
            query=signed_query,
            nonce=req_nonce,
            nonce_cache=self.server.hub.nonce_cache,
            allow_legacy_v1=False,
        ):
            self._send_json(401, {"error": "rendezvous Ed25519 authentication failed"})
            return None
        clean_id = _sanitize_node_id(node_id)
        if not clean_id:
            self._send_json(400, {"error": "invalid X-Avalon-Node identifier"})
            return None
        return clean_id, pub_hex, sig

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        hub: EdgeHub = self.server.hub
        if path == "/healthz":
            return self._send_json(
                200,
                {
                    "service": "avalon-edge-relay",
                    "mode": "zero-inbound-relay",
                    "nodes_online": hub.nodes_online(),
                    "rendezvous_nodes": hub.rendezvous.registered_nodes_count(),
                    "rendezvous": True,
                    "e2ee_relay": True,
                    "version": 2,
                },
            )
        if path == "/.well-known/oauth-protected-resource":
            return self._send_json(200, hub.protected_resource_metadata(self._base_url()))
        if path == "/.well-known/oauth-authorization-server":
            return self._send_json(200, hub.authorization_server_metadata(self._base_url()))
        if path == "/rendezvous/pair/status":
            auth = self._authenticate_rendezvous_ed25519(
                "GET", path, b"", query=parsed.query, allow_query_auth=True
            )
            if auth is None:
                return
            caller_node_id, caller_pub, _ = auth
            qs = parse_qs(parsed.query, keep_blank_values=False)
            code = (qs.get("code") or [""])[0].strip()
            if not code:
                return self._send_json(400, {"error": "code query parameter required"})
            client_ip = str(self.client_address[0]) if self.client_address else "unknown"
            status, payload = hub.rendezvous.get_pairing_status(
                code=code,
                caller_node_id=caller_node_id,
                caller_ed25519_pub=caller_pub,
                client_key=client_ip,
            )
            return self._send_json(status, payload)
        return self._send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        hub: EdgeHub = self.server.hub
        raw = self._read_body()
        if raw is None:
            return

        # --- v3.3 Rendezvous & E2EE Blind Relay routes ---
        if path == "/rendezvous/register":
            auth = self._authenticate_rendezvous_ed25519("POST", path, raw, query=parsed.query)
            if auth is None:
                return
            caller_node_id, caller_pub, _ = auth
            try:
                req = _loads_json_strict(raw.decode("utf-8")) if raw else {}
            except ValueError:
                return self._send_json(400, {"error": "invalid json"})
            if not isinstance(req, dict):
                return self._send_json(400, {"error": "json object required"})
            req_node = str(req.get("node_id") or caller_node_id).strip().lower()
            if req_node != caller_node_id:
                return self._send_json(403, {"error": "node_id must match authenticated X-Avalon-Node"})
            status, result = hub.rendezvous.register_node(
                node_id=caller_node_id,
                ed25519_pub=caller_pub,
                display_name=req.get("display_name") or "",
                form_id=req.get("form") or req.get("form_id") or "knight",
                role_title=str(req.get("role_title") or ""),
                visual_preset=str(req.get("visual_preset") or ""),
                persona_meta=req.get("persona_meta"),
                endpoints=req.get("endpoints") or [],
            )
            return self._send_json(status, result)

        if path == "/rendezvous/pair/create":
            auth = self._authenticate_rendezvous_ed25519("POST", path, raw, query=parsed.query)
            if auth is None:
                return
            caller_node_id, caller_pub, _ = auth
            try:
                req = _loads_json_strict(raw.decode("utf-8")) if raw else {}
            except ValueError:
                return self._send_json(400, {"error": "invalid json"})
            if not isinstance(req, dict):
                return self._send_json(400, {"error": "json object required"})
            offer = req.get("offer") if isinstance(req.get("offer"), dict) else req
            x25519_pub = offer.get("x25519_pub") or req.get("x25519_pub") or ""
            offer_sig = offer.get("signature") or req.get("offer_signature") or ""
            offer_exp = offer.get("expires_at") if offer.get("expires_at") is not None else req.get("offer_expires_at")
            if offer_exp is None:
                offer_exp = req.get("expires_at")
            code = req.get("code") if req.get("code") is not None else offer.get("room_code")
            if code == "":
                code = None
            status, result = hub.rendezvous.create_pairing_room(
                creator_node_id=caller_node_id,
                creator_ed25519_pub=caller_pub,
                creator_x25519_pub=str(x25519_pub),
                offer_signature=str(offer_sig),
                offer_expires_at=offer_exp,
                code=code,
                code_format=str(req.get("code_format") or "6digit"),
                ttl_seconds=req.get("ttl_seconds", DEFAULT_PAIR_TTL_SECONDS),
                display_name=str(req.get("display_name") or ""),
                form_id=str(req.get("form") or req.get("form_id") or "knight"),
                role_title=str(req.get("role_title") or ""),
                visual_preset=str(req.get("visual_preset") or ""),
                persona_meta=req.get("persona_meta"),
                endpoints=req.get("endpoints") or [],
            )
            return self._send_json(status, result)

        if path == "/rendezvous/pair/join":
            auth = self._authenticate_rendezvous_ed25519("POST", path, raw, query=parsed.query)
            if auth is None:
                return
            caller_node_id, caller_pub, _ = auth
            try:
                req = _loads_json_strict(raw.decode("utf-8")) if raw else {}
            except ValueError:
                return self._send_json(400, {"error": "invalid json"})
            if not isinstance(req, dict):
                return self._send_json(400, {"error": "json object required"})
            offer = req.get("offer") if isinstance(req.get("offer"), dict) else req
            code = req.get("code") or offer.get("room_code") or ""
            x25519_pub = offer.get("x25519_pub") or req.get("x25519_pub") or ""
            offer_sig = offer.get("signature") or req.get("offer_signature") or ""
            offer_exp = offer.get("expires_at") if offer.get("expires_at") is not None else req.get("offer_expires_at")
            if offer_exp is None:
                offer_exp = req.get("expires_at")
            client_ip = str(self.client_address[0]) if self.client_address else "unknown"
            status, result = hub.rendezvous.join_pairing_room(
                code=str(code),
                joiner_node_id=caller_node_id,
                joiner_ed25519_pub=caller_pub,
                joiner_x25519_pub=str(x25519_pub),
                offer_signature=str(offer_sig),
                offer_expires_at=offer_exp,
                display_name=str(req.get("display_name") or ""),
                form_id=str(req.get("form") or req.get("form_id") or "traveler"),
                role_title=str(req.get("role_title") or ""),
                visual_preset=str(req.get("visual_preset") or ""),
                persona_meta=req.get("persona_meta"),
                endpoints=req.get("endpoints") or [],
                client_key=client_ip,
            )
            return self._send_json(status, result)

        if path == "/rendezvous/pair/confirm":
            auth = self._authenticate_rendezvous_ed25519("POST", path, raw, query=parsed.query)
            if auth is None:
                return
            caller_node_id, caller_pub, _ = auth
            try:
                req = _loads_json_strict(raw.decode("utf-8")) if raw else {}
            except ValueError:
                return self._send_json(400, {"error": "invalid json"})
            if not isinstance(req, dict) or not req.get("code"):
                return self._send_json(400, {"error": "code required"})
            client_ip = str(self.client_address[0]) if self.client_address else "unknown"
            status, result = hub.rendezvous.confirm_pairing_room(
                code=str(req.get("code")),
                caller_node_id=caller_node_id,
                caller_ed25519_pub=caller_pub,
                sas_fingerprint=req.get("sas_fingerprint"),
                client_key=client_ip,
            )
            return self._send_json(status, result)

        if path == "/rendezvous/resolve":
            auth = self._authenticate_rendezvous_ed25519("POST", path, raw, query=parsed.query)
            if auth is None:
                return
            caller_node_id, caller_pub, _ = auth
            try:
                req = _loads_json_strict(raw.decode("utf-8")) if raw else {}
            except ValueError:
                return self._send_json(400, {"error": "invalid json"})
            if not isinstance(req, dict):
                return self._send_json(400, {"error": "json object required"})
            target = str(req.get("target_node_id") or req.get("node_id") or "").strip()
            if not target:
                return self._send_json(400, {"error": "target_node_id required"})
            status, result = hub.rendezvous.resolve_node(
                caller_node_id=caller_node_id,
                caller_ed25519_pub=caller_pub,
                target_node_id=target,
                expected_ed25519_pub=req.get("expected_ed25519_pub") or req.get("peer_ed25519_pub"),
            )
            return self._send_json(status, result)

        if path == "/relay/send":
            auth = self._authenticate_rendezvous_ed25519("POST", path, raw, query=parsed.query)
            if auth is None:
                return
            caller_node_id, caller_pub, req_sig = auth
            try:
                req = _loads_json_strict(raw.decode("utf-8")) if raw else {}
            except ValueError:
                return self._send_json(400, {"error": "invalid json"})
            if not isinstance(req, dict):
                return self._send_json(400, {"error": "json object required"})
            envelope = req.get("envelope")
            to_node = req.get("to_node_id") or (envelope.get("to_node") if isinstance(envelope, dict) else "")
            status, result = hub.rendezvous.enqueue_blind_message(
                from_node_id=caller_node_id,
                from_ed25519_pub=caller_pub,
                to_node_id=str(to_node or ""),
                envelope=envelope,
                request_signature=req_sig,
                ttl_seconds=req.get("ttl_seconds", DEFAULT_MAILBOX_TTL_SECONDS),
            )
            return self._send_json(status, result)

        if path == "/relay/poll":
            auth = self._authenticate_rendezvous_ed25519("POST", path, raw, query=parsed.query)
            if auth is None:
                return
            caller_node_id, caller_pub, _ = auth
            try:
                req = _loads_json_strict(raw.decode("utf-8")) if raw else {}
            except ValueError:
                return self._send_json(400, {"error": "invalid json"})
            if not isinstance(req, dict):
                return self._send_json(400, {"error": "json object required"})
            raw_wait = req.get("wait", 0.0)
            raw_max = req.get("max_items", 16)
            try:
                wait_s = _parse_float_strict(raw_wait, field="wait")
                max_items = _parse_int_strict(raw_max, field="max_items")
            except ValueError:
                return self._send_json(400, {"error": "invalid wait or max_items"})
            status, result = hub.rendezvous.poll_blind_mailbox(
                node_id=caller_node_id,
                ed25519_pub=caller_pub,
                wait_seconds=wait_s,
                max_items=max_items,
            )
            return self._send_json(status, result)

        # --- Legacy OAuth 2.1 + Outbound Edge Tunnel routes (100% preserved) ---
        if path == "/oauth/token":
            ctype = self.headers.get_content_type()
            if ctype == "application/json":
                try:
                    parsed_body = _loads_json_strict(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    return self._send_json(400, {"error": "invalid_request"})
                if not isinstance(parsed_body, dict):
                    return self._send_json(400, {"error": "invalid_request"})
                params = {str(k): str(v) for k, v in parsed_body.items() if v is not None}
            else:
                qs = parse_qs(raw.decode("utf-8", errors="ignore"), keep_blank_values=True)
                params = {k: v[0] for k, v in qs.items() if v}
            status, result = hub.exchange_token(params, basic_auth=self._parse_basic_auth())
            return self._send_json(status, result)

        if path == "/edge/poll":
            slot = self._authenticate_node_hmac("POST", path, raw)
            if not slot:
                return
            try:
                req = _loads_json_strict(raw.decode("utf-8")) if raw else {}
            except ValueError:
                return self._send_json(400, {"error": "invalid json"})
            if not isinstance(req, dict):
                return self._send_json(400, {"error": "json object required"})
            raw_wait = req.get("wait", 0.0)
            raw_max = req.get("max_items", 16)
            try:
                wait_s = _parse_float_strict(raw_wait, field="wait")
                max_items = _parse_int_strict(raw_max, field="max_items")
            except ValueError:
                return self._send_json(400, {"error": "invalid wait or max_items"})
            envelopes = hub.poll_node(slot.node_id, wait_seconds=wait_s, max_items=max_items)
            return self._send_json(
                200,
                {"node_id": slot.node_id, "envelopes": envelopes, "server_time": int(time.time())},
            )

        if path == "/edge/reply":
            slot = self._authenticate_node_hmac("POST", path, raw)
            if not slot:
                return
            try:
                req = _loads_json_strict(raw.decode("utf-8"))
            except ValueError:
                return self._send_json(400, {"error": "invalid json"})
            if not isinstance(req, dict) or not isinstance(req.get("envelope_id"), str):
                return self._send_json(400, {"error": "envelope_id required"})
            raw_status = req.get("status", 200)
            try:
                reply_status = _parse_int_strict(raw_status, field="status")
            except ValueError:
                return self._send_json(400, {"error": "invalid status"})
            ok = hub.complete_reply(
                slot.node_id,
                req["envelope_id"],
                status=reply_status,
                body=req.get("body") if isinstance(req.get("body"), dict) else {},
                headers=req.get("headers") if isinstance(req.get("headers"), dict) else {},
            )
            if not ok:
                return self._send_json(404, {"error": "envelope not pending"})
            return self._send_json(200, {"ok": True})

        if path == "/mcp":
            auth = self.headers.get("Authorization", "")
            token = auth[7:].strip() if auth.startswith("Bearer ") else ""
            claims = hub.verify_access_token(token)
            if not claims:
                meta_url = f"{self._base_url()}/.well-known/oauth-protected-resource"
                return self._send_json(
                    401,
                    {"error": "unauthorized", "error_description": "Valid OAuth 2.1 Bearer token required"},
                    extra_headers={"WWW-Authenticate": f'Bearer resource_metadata="{meta_url}"'},
                )
            if self.headers.get_content_type() != "application/json":
                return self._send_json(415, {"error": "Content-Type must be application/json"})
            try:
                rpc = _loads_json_strict(raw.decode("utf-8"))
            except ValueError:
                return self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            if not isinstance(rpc, dict) or rpc.get("jsonrpc") != "2.0" or not isinstance(rpc.get("method"), str):
                return self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})

            envelope = {
                "envelope_id": secrets.token_hex(16),
                "kind": "mcp",
                "node_id": claims["node_id"],
                "sub": claims["sub"],
                "client_id": claims["client_id"],
                "scopes": [s for s in str(claims.get("scope", "")).split() if s],
                "received_at": int(time.time()),
                "payload": rpc,
            }
            is_notification = ("id" not in rpc or rpc.get("id") is None) and rpc["method"].startswith("notifications/")
            if is_notification:
                ok, reason = hub.enqueue_async(claims["node_id"], envelope)
                if not ok:
                    return self._send_json(503, {"error": reason})
                return self._send_empty(202)

            status, body, extra = hub.enqueue_and_wait(claims["node_id"], envelope)
            return self._send_json(status, body, extra_headers=extra)

        if path in {"/webhook/email", "/webhook/bot"}:
            kind = "webhook_email" if path == "/webhook/email" else "webhook_bot"
            node_id = self.headers.get("X-Avalon-Node", "").strip()
            slot = hub.get_node(node_id or None)
            if not slot:
                return self._send_json(404, {"error": "target node not found"})
            sig = self.headers.get("X-Avalon-Signature", "").strip()
            auth = self.headers.get("Authorization", "")
            authorized = False
            if sig and verify_webhook_signature(slot.webhook_secret, raw, sig):
                authorized = True
            elif auth.startswith("Bearer "):
                claims = hub.verify_access_token(auth[7:].strip())
                if claims and claims.get("node_id") == slot.node_id and "webhook:ingest" in claims.get("scope", "").split():
                    authorized = True
            if not authorized:
                return self._send_json(401, {"error": "webhook signature or Bearer token invalid"})

            ctype = self.headers.get_content_type()
            if ctype == "application/json":
                try:
                    payload = _loads_json_strict(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    return self._send_json(400, {"error": "invalid webhook json"})
            else:
                payload = {"raw_eml": raw.decode("utf-8", errors="replace"), "content_type": ctype}

            envelope = {
                "envelope_id": secrets.token_hex(16),
                "kind": kind,
                "node_id": slot.node_id,
                "source": self.headers.get("X-Avalon-Source", "external"),
                "received_at": int(time.time()),
                "payload": payload,
            }
            ok, result = hub.enqueue_async(slot.node_id, envelope)
            if not ok:
                return self._send_json(503, {"error": result})
            return self._send_json(202, {"accepted": True, "envelope_id": result, "queued": True})

        return self._send_json(404, {"error": "not found"})


class EdgeRelayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        hub: EdgeHub,
        *,
        tls_cert: str | Path | None = None,
        tls_key: str | Path | None = None,
    ):
        self.hub = hub
        self.tls_enabled = False
        super().__init__(address, EdgeRelayHandler)
        if bool(tls_cert) != bool(tls_key):
            self.server_close()
            raise ValueError("both --tls-cert and --tls-key must be specified together")
        if tls_cert and tls_key:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(str(tls_cert), str(tls_key))
            try:
                # SEC-P0-08: Disable synchronous handshake on accept() so stalled TCP clients
                # cannot freeze the main accept thread; handshake runs bounded inside worker thread.
                self.socket = ctx.wrap_socket(
                    self.socket,
                    server_side=True,
                    do_handshake_on_connect=False,
                )
            except BaseException:
                self.server_close()
                raise
            self.tls_enabled = True

    def process_request_thread(self, request, client_address):
        if self.tls_enabled and isinstance(request, ssl.SSLSocket):
            try:
                request.settimeout(TLS_HANDSHAKE_TIMEOUT_SECONDS)
                request.do_handshake()
                # Bound post-TLS socket timeout (greater than max 25s long-poll wait) to prevent slowloris hangs.
                request.settimeout(max(float(EdgeRelayHandler.timeout), 60.0))
            except Exception:
                try:
                    self.shutdown_request(request)
                except Exception:
                    pass
                return
        super().process_request_thread(request, client_address)

    def shutdown(self):
        self.hub.shutdown_waiters()
        super().shutdown()

    def server_close(self):
        try:
            self.hub.close()
        except Exception:
            pass
        super().server_close()


def create_edge_server(
    host: str = "127.0.0.1",
    port: int = 8790,
    *,
    hub: EdgeHub | None = None,
    public_base_url: str | None = None,
    state_dir: str | Path | None = None,
    tls_cert: str | Path | None = None,
    tls_key: str | Path | None = None,
) -> EdgeRelayServer:
    if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
        raise ValueError("port must be an integer between 0 and 65535")
    scheme = "https" if (tls_cert and tls_key) else "http"
    resolved_hub = hub or EdgeHub(
        public_base_url=public_base_url or f"{scheme}://{host}:{port}",
        state_dir=state_dir,
    )
    return EdgeRelayServer((host, port), resolved_hub, tls_cert=tls_cert, tls_key=tls_key)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Avalon self-hostable Zero-Inbound Cloud Edge Relay, Rendezvous & E2EE Blind Relay"
    )
    parser.add_argument("command", nargs="?", choices=["serve"], default=None, help="Optional 'serve' subcommand")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--state", type=Path, default=None, help="SQLite persistence directory (e.g. /data)")
    parser.add_argument("--public-url", default=os.environ.get("AVALON_PUBLIC_URL", ""))
    parser.add_argument("--node-id", default=os.environ.get("AVALON_EDGE_NODE_ID", "local-avalon"))
    parser.add_argument("--node-secret-env", default="AVALON_EDGE_SECRET")
    parser.add_argument("--tls-cert", type=Path, default=None, help="Optional TLS certificate PEM path")
    parser.add_argument("--tls-key", type=Path, default=None, help="Optional TLS private key PEM path")
    return parser


def main(argv=None):
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if bool(args.tls_cert) != bool(args.tls_key):
        raise SystemExit("Both --tls-cert and --tls-key are required when enabling TLS")

    secret = os.environ.get(args.node_secret_env, "").strip()
    rendezvous_mode = (args.command == "serve") or (args.state is not None)
    if not secret and not rendezvous_mode:
        raise SystemExit(
            f"Set {args.node_secret_env} for legacy HMAC tunnel mode, or pass `serve --state <dir>` for Rendezvous/E2EE mode"
        )

    scheme = "https" if args.tls_cert else "http"
    public_url = args.public_url.strip() or f"{scheme}://{args.host}:{args.port}"
    hub = EdgeHub(public_base_url=public_url, state_dir=args.state)
    if secret:
        hub.register_node(args.node_id, secret)

    with create_edge_server(
        args.host,
        args.port,
        hub=hub,
        tls_cert=args.tls_cert,
        tls_key=args.tls_key,
    ) as server:
        mode_desc = "Rendezvous+E2EE+Edge" if secret else "Rendezvous+E2EE"
        print(
            f"Avalon Edge Relay ({mode_desc}) listening on {scheme}://{args.host}:{server.server_port}",
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
