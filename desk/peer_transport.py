"""Unified Private Peer Endpoint, LAN UDP Discovery, and 3-Tier E2EE Data Plane.

Pure Python + `cryptography` (zero external `openssl` CLI, zero POSIX `fcntl` dependency)
so both Windows and Linux Avalon nodes share identical zero-config Tailscale/LAN direct
pairing and explicit opt-in fallback to E2EE blind relay:

1. `PeerEndpointServer` (default TCP :8768, supports port=0 for tests):
   - Enforces strict private-address ingress allowlist (loopback, RFC1918, Tailscale
     100.64.0.0/10, IPv6 ULA fc00::/7, IPv6 link-local fe80::/10); rejects any public
     source IP with HTTP 403.
   - Exposes exactly 4 minimal endpoints:
       GET  /peer/healthz
       POST /peer/pair/join     (auto-destroys active rooms after 5 failed guesses)
       POST /peer/pair/status   (participant-only status & joiner SAS confirmation)
       POST /peer/envelope      (Ed25519-authenticated AEAD E2EE envelope ingress)
2. `LanDiscoveryService` (default UDP :8769):
   - Private/LAN-only lightweight discovery announcer & prober.
   - NEVER broadcasts room codes or code hashes; only advertises
     `{"service": "avalon-pair-v1", "node_id", "peer_port", "pair_open"}`.
   - Tolerates bind failures cleanly without blocking main Relay startup.
3. `NodeTransport` & `handle_incoming_envelope`:
   - Deterministic 3-tier E2EE envelope delivery (v3.6 Tailscale-first):
       Tier 1: tailscale_direct (~2.0s) -> Tier 2: lan_direct (~1.5s) -> Tier 3: e2ee_relay (explicit opt-in)
   - Unified inbound dispatcher shared by `PeerEndpointServer` and `RendezvousWorker`
     handling `heartbeat`, `heartbeat_ack`, `node_command` (including signed `ping`/`pong`,
     `saber_command`, `a2a_jsonrpc`, `discussion_invite`, `discussion_message`, `vault_blob_fetch`),
     and `node_reply` (verifying Ed25519 receipt signatures and waking `wait_for_reply`).
   - Built-in 25s background heartbeat loop keeping paired nodes continuously online.
"""
from __future__ import annotations

import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from http import client as http_client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import select
import socket
import ssl
import struct
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from . import e2ee
from .fs_compat import ensure_private_dir, ensure_private_file_permissions
from .net_bind import ExclusiveTCPServerMixin
from .store import Fault, as_json, timestamp, uid


DEFAULT_PEER_PORT = 8768
DEFAULT_UDP_DISCOVERY_PORT = 8769
DEFAULT_SABER_PORT = 8779
DISCOVERY_SERVICE_TAG = "avalon-pair-v1"
LAN_DISCOVERY_MULTICAST_GROUP = "239.255.87.69"
MAX_PEER_BODY_BYTES = 256 * 1024
MAX_LOCAL_SABER_BODY_BYTES = 2 * 1024 * 1024
MAX_VAULT_BLOB_CHUNK_BYTES = 131072  # 128 KiB hard ceiling per vault_blob_fetch chunk
MAX_CANDIDATE_ENDPOINTS = 8
MAX_PAIR_JOIN_FAILURES = 5
PAIR_RATE_LIMIT_WINDOW_SECONDS = 60.0
DEFAULT_DIRECT_ROUTE_ORDER: tuple[str, ...] = ("tailscale_direct", "lan_direct")
CONTROLLED_DISCUSSION_VAULT_KINDS = frozenset({
    "discussion_invite",
    "discussion_message",
    "vault_blob_fetch",
})
COMMAND_KINDS = frozenset({
    "ping",
    "saber_command",
    "a2a_jsonrpc",
    "discussion_invite",
    "discussion_message",
    "vault_blob_fetch",
})
SYNC_ENVELOPE_TYPES = frozenset({"sync_push", "sync_pull", "sync_ack"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_DISCUSSION_MSG_KINDS = frozenset({"chat", "system", "note", "handoff"})
UNIFIED_PAIR_ERROR_MSG = "pairing room unavailable or unauthorized"
HEARTBEAT_INTERVAL_SECONDS = 25.0
LAN_FAST_CONNECT_TIMEOUT = 0.4
LAN_DIRECT_TIMEOUT = 1.5
TAILSCALE_DIRECT_TIMEOUT = 2.0
PING_READ_TIMEOUT = 2.5
DEFAULT_COMMAND_READ_TIMEOUT = 25.0
MAX_COMMAND_READ_TIMEOUT = 60.0
LAST_GOOD_ENDPOINTS_FILE = "peer-last-good.json"

EWMA_ALPHA = 0.3
CIRCUIT_FAILURE_THRESHOLD = 2
CIRCUIT_COOLDOWN_SCHEDULE: tuple[float, ...] = (5.0, 15.0, 45.0, 120.0)
HYSTERESIS_UPGRADE_SUCCESSES = 2
HAPPY_EYEBALLS_STAGGER_SECONDS = 0.15
DIRECT_UPGRADE_PROBE_INTERVAL_SECONDS = 20.0

_PRIVATE_V4_NETS = (
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),
)
_RFC1918_V4_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_TAILSCALE_V4_NET = ipaddress.IPv4Network("100.64.0.0/10")
_LOOPBACK_V4_NET = ipaddress.IPv4Network("127.0.0.0/8")

_ULA_V6_NET = ipaddress.IPv6Network("fc00::/7")
_LINK_LOCAL_V6_NET = ipaddress.IPv6Network("fe80::/10")
_LOOPBACK_V6_NET = ipaddress.IPv6Network("::1/128")

_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: dict[str, threading.RLock] = {}


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _parse_float_strict(raw: Any) -> float:
    if isinstance(raw, bool) or raw is None:
        raise ValueError("invalid float")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError("non-finite float")
    return val


def _loads_json_strict(text: str) -> Any:
    return json.loads(
        text,
        parse_constant=_reject_json_constant,
        parse_float=_parse_float_strict,
    )


_PEER_TX_LOCKS_GUARD = threading.Lock()
_PEER_TX_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_PEER_LAST_PRIORITY_TX: dict[tuple[str, str], float] = {}
_HEARTBEAT_SUPPRESS_SECONDS = 2.0


def _session_lock_for(state_dir: str | Path) -> threading.RLock:
    key = str(Path(state_dir).resolve(strict=False))
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[key] = lock
        return lock


def _peer_tx_key(state_dir: str | Path, peer_node_id: str) -> tuple[str, str]:
    return (str(Path(state_dir).resolve(strict=False)), str(peer_node_id or "").strip().lower())


def _tx_lock_for(state_dir: str | Path, peer_node_id: str) -> threading.Lock:
    """Serialize E2EE encrypt+transmit per (state_dir, peer) to preserve strict monotonic tx_seq ordering."""
    key = _peer_tx_key(state_dir, peer_node_id)
    with _PEER_TX_LOCKS_GUARD:
        lock = _PEER_TX_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PEER_TX_LOCKS[key] = lock
        return lock


def _mark_priority_tx(state_dir: str | Path, peer_node_id: str) -> None:
    key = _peer_tx_key(state_dir, peer_node_id)
    with _PEER_TX_LOCKS_GUARD:
        _PEER_LAST_PRIORITY_TX[key] = time.monotonic()


def _recent_priority_tx(state_dir: str | Path, peer_node_id: str, *, window: float = _HEARTBEAT_SUPPRESS_SECONDS) -> bool:
    key = _peer_tx_key(state_dir, peer_node_id)
    with _PEER_TX_LOCKS_GUARD:
        ts = _PEER_LAST_PRIORITY_TX.get(key, 0.0)
    return ts > 0.0 and (time.monotonic() - ts) < window


def save_peer_session_locked(state_dir: str | Path, session: e2ee.E2EESession) -> None:
    with e2ee.e2ee_sessions_lock(state_dir):
        e2ee.save_e2ee_session(state_dir, session, update_mode="all")


def delete_peer_session_locked(state_dir: str | Path, peer_node_id: str) -> bool:
    """Atomically remove a peer's E2EE session keys from `<state>/e2ee-sessions.json`."""
    return e2ee.delete_e2ee_session(state_dir, peer_node_id)


def encrypt_for_peer(
    state_dir: str | Path,
    peer_node_id: str,
    payload: bytes | str | dict[str, Any] | list[Any],
    *,
    msg_id: str | None = None,
) -> tuple[dict[str, Any], e2ee.E2EESession]:
    with e2ee.e2ee_sessions_lock(state_dir):
        sess = e2ee.load_e2ee_session(state_dir, peer_node_id)
        if sess is None:
            raise Fault(404, f"找不到与节点 {peer_node_id} 的 E2EE 会话密钥")
        env = sess.encrypt(payload, msg_id=msg_id)
        e2ee.save_e2ee_session(state_dir, sess, update_mode="tx")
        return env, sess


def decrypt_from_peer(
    state_dir: str | Path,
    peer_node_id: str,
    envelope: dict[str, Any],
    *,
    expected_ed25519_pub: str | None = None,
) -> tuple[bytes, e2ee.E2EESession]:
    with e2ee.e2ee_sessions_lock(state_dir):
        sess = e2ee.load_e2ee_session(state_dir, peer_node_id)
        if sess is None:
            raise Fault(404, f"找不到与节点 {peer_node_id} 的 E2EE 会话密钥")
        if expected_ed25519_pub:
            if sess.peer_ed25519_pub.strip().lower() != str(expected_ed25519_pub).strip().lower():
                raise e2ee.SignatureError("peer Ed25519 identity key mismatch for E2EE session")
        plaintext = sess.decrypt(envelope)
        e2ee.save_e2ee_session(state_dir, sess, update_mode="rx")
        return plaintext, sess


def is_allowed_private_peer_ip(addr: str | None) -> bool:
    """Allow ONLY loopback, RFC1918, Tailscale 100.64.0.0/10, IPv6 ULA fc00::/7, IPv6 link-local fe80::/10."""
    if not addr or not isinstance(addr, str):
        return False
    raw = addr.strip()
    if "%" in raw:
        # Strip IPv6 zone index (e.g. fe80::1%eth0)
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped
        if mapped is not None:
            ip = mapped
        else:
            if ip.is_unspecified or ip.is_multicast:
                return False
            return (
                ip in _LOOPBACK_V6_NET
                or ip in _ULA_V6_NET
                or ip in _LINK_LOCAL_V6_NET
            )
    if ip.is_unspecified or ip.is_multicast:
        return False
    return any(ip in net for net in _PRIVATE_V4_NETS)


def classify_peer_ip(addr: str | None, *, allow_loopback: bool = False) -> str | None:
    """Classify a peer IP as 'lan', 'tailscale', or None (rejected/public)."""
    if not addr or not isinstance(addr, str):
        return None
    raw = addr.strip()
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped
        if mapped is not None:
            ip = mapped
        else:
            if ip.is_unspecified or ip.is_multicast:
                return None
            if ip in _LOOPBACK_V6_NET:
                return "lan" if allow_loopback else None
            if ip in _ULA_V6_NET or ip in _LINK_LOCAL_V6_NET:
                return "lan"
            return None
    if ip.is_unspecified or ip.is_multicast:
        return None
    if ip in _LOOPBACK_V4_NET:
        return "lan" if allow_loopback else None
    if any(ip in net for net in _RFC1918_V4_NETS):
        return "lan"
    if ip in _TAILSCALE_V4_NET:
        return "tailscale"
    return None


def classify_transport_for_ip(addr: str | None) -> str:
    kind = classify_peer_ip(addr, allow_loopback=True)
    if kind == "tailscale":
        return "tailscale_direct"
    return "lan_direct"


_DOCKER_DEFAULT_V4_NET = ipaddress.IPv4Network("172.17.0.0/16")
_RFC1918_172_V4_NET = ipaddress.IPv4Network("172.16.0.0/12")
_KNOWN_VIRTUAL_BRIDGE_IPS = frozenset({
    "192.168.122.1",  # libvirt virbr0
    "192.168.56.1",   # VirtualBox Host-Only
    "192.168.137.1",  # Windows ICS / Hyper-V default switch
})


def is_virtual_bridge_ipv4(addr: str | None) -> bool:
    """Return True for common local container/VM bridge gateways (Docker/Podman/WSL/libvirt/VirtualBox)."""
    if not addr or not isinstance(addr, str):
        return False
    raw = addr.strip()
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped
        if mapped is None:
            return False
        ip = mapped
    s = str(ip)
    if s in _KNOWN_VIRTUAL_BRIDGE_IPS:
        return True
    if ip in _DOCKER_DEFAULT_V4_NET:
        return True
    if ip in _RFC1918_172_V4_NET and ip.packed[3] == 1:
        # Container / WSL / Hyper-V bridge gateways (172.16-31.*.1)
        return True
    return False


def _ipv4_slash24(addr: str | None) -> str:
    if not addr or not isinstance(addr, str):
        return ""
    try:
        ip = ipaddress.ip_address(addr.strip())
    except ValueError:
        return ""
    if isinstance(ip, ipaddress.IPv6Address):
        ip = ip.ipv4_mapped
        if ip is None:
            return ""
    parts = str(ip).split(".")
    return ".".join(parts[:3]) if len(parts) == 4 else ""


def _endpoint_url_and_host(ep: dict[str, Any]) -> tuple[str, str]:
    url = str(ep.get("url") or "").strip()
    host = str(ep.get("host") or "").strip()
    if not url and host and ep.get("port"):
        url = f"http://{host}:{ep['port']}"
    if not host and url:
        host = str(urlsplit(url).hostname or "")
    return url, host


def _is_loopback_host(host: str | None) -> bool:
    if not host or not isinstance(host, str):
        return False
    raw = host.strip()
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    if raw.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_loopback)


def _classify_endpoint_kind(
    ep: dict[str, Any],
    *,
    allow_loopback: bool = False,
) -> str | None:
    """Classify endpoint as 'tailscale' or 'lan' strictly via IP (honoring explicit 'tailscale' only on loopback when allowed)."""
    _, host = _endpoint_url_and_host(ep)
    kind = classify_peer_ip(host, allow_loopback=allow_loopback)
    if kind is None:
        return None
    if allow_loopback and _is_loopback_host(host) and str(ep.get("kind") or "").strip().lower() == "tailscale":
        return "tailscale"
    return kind


def sort_peer_endpoints(
    endpoints: list[dict[str, Any]],
    *,
    last_good_url: str = "",
    local_lan_ips: list[str] | set[str] | None = None,
    allow_loopback: bool = False,
    prefer_tailscale: bool = True,
) -> list[dict[str, Any]]:
    """Prioritize peer endpoints: last_good_url -> Tailscale (when prefer_tailscale) -> same /24 LAN -> real LAN -> virtual bridges last."""
    local_prefixes = {
        _ipv4_slash24(ip)
        for ip in (local_lan_ips or [])
        if _ipv4_slash24(ip) and not is_virtual_bridge_ipv4(ip)
    }
    clean_last_good = str(last_good_url or "").strip().rstrip("/")

    ranked: list[tuple[tuple[int, int, int, int, int, int], dict[str, Any]]] = []
    for idx, ep in enumerate(endpoints):
        if not isinstance(ep, dict):
            continue
        ep_url, host = _endpoint_url_and_host(ep)
        norm_url = ep_url.rstrip("/")
        is_last_good = bool(clean_last_good and norm_url == clean_last_good)
        is_virtual = is_virtual_bridge_ipv4(host)
        same_subnet = bool(host and not is_virtual and _ipv4_slash24(host) in local_prefixes)
        is_loopback = _is_loopback_host(host)
        if is_loopback and not allow_loopback:
            continue
        ep_kind = _classify_endpoint_kind(ep, allow_loopback=allow_loopback)
        is_tailscale = ep_kind == "tailscale"
        key = (
            0 if is_last_good else 1,
            0 if (prefer_tailscale and is_tailscale) else 1,
            0 if same_subnet else 1,
            1 if is_virtual else 0,
            0 if is_loopback else 1,
            idx,
        )
        ranked.append((key, ep))
    ranked.sort(key=lambda pair: pair[0])
    return [ep for _, ep in ranked]


def read_last_good_endpoints(state_dir: str | Path) -> dict[str, str]:
    state = Path(state_dir)
    path = state / LAST_GOOD_ENDPOINTS_FILE
    lock = _session_lock_for(state)
    with lock:
        if not path.is_file() or path.is_symlink():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            str(k).strip().lower(): str(v).strip()
            for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
        }


def get_last_good_endpoint(state_dir: str | Path, peer_node_id: str) -> str:
    return read_last_good_endpoints(state_dir).get(str(peer_node_id or "").strip().lower(), "")


def record_last_good_endpoint(state_dir: str | Path, peer_node_id: str, endpoint_url: str) -> None:
    clean_id = str(peer_node_id or "").strip().lower()
    raw_url = str(endpoint_url or "").strip().rstrip("/")
    if not clean_id or not raw_url:
        return
    try:
        clean_url, _ = sanitize_peer_base_url(raw_url, allow_loopback=True)
    except Fault:
        return
    state = Path(state_dir)
    path = state / LAST_GOOD_ENDPOINTS_FILE
    lock = _session_lock_for(state)
    with lock:
        current: dict[str, str] = {}
        if path.is_file() and not path.is_symlink():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    current = {
                        str(k).strip().lower(): str(v).strip()
                        for k, v in loaded.items()
                        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
                    }
            except (OSError, ValueError):
                current = {}
        if current.get(clean_id) == clean_url:
            return
        current[clean_id] = clean_url
        ensure_private_dir(state, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=state, prefix=".peer-lg-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(current, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            ensure_private_file_permissions(tmp_name, 0o600)
            e2ee._replace_with_retry(tmp_name, path)
            ensure_private_file_permissions(path, 0o600)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def delete_last_good_endpoint(state_dir: str | Path, peer_node_id: str) -> bool:
    """Atomically remove a peer's cached last-good endpoint from `<state>/peer-last-good.json`."""
    clean_id = str(peer_node_id or "").strip().lower()
    if not clean_id:
        return False
    state = Path(state_dir)
    path = state / LAST_GOOD_ENDPOINTS_FILE
    lock = _session_lock_for(state)
    with lock:
        if not path.is_file() or path.is_symlink():
            return False
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(loaded, dict):
            return False
        keys_to_remove = [k for k in loaded.keys() if str(k).strip().lower() == clean_id]
        if not keys_to_remove:
            return False
        for k in keys_to_remove:
            loaded.pop(k, None)
        ensure_private_dir(state, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=state, prefix=".peer-lg-del-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(loaded, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            ensure_private_file_permissions(tmp_name, 0o600)
            e2ee._replace_with_retry(tmp_name, path)
            ensure_private_file_permissions(path, 0o600)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return True


def sanitize_peer_base_url(raw_url: str, *, allow_loopback: bool = False) -> tuple[str, str]:
    """Validate a direct peer http(s)://host:port URL (blocking public SSRF) and return (clean_url, kind)."""
    text = str(raw_url or "").strip()
    if not text or len(text) > 256:
        raise Fault(400, "直连节点地址无效")
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise Fault(400, "直连节点地址格式无效")
    if parsed.query or parsed.fragment:
        raise Fault(400, "直连节点地址不应包含查询参数或锚点")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not 1 <= port <= 65535:
        raise Fault(400, "直连节点端口无效")
    kind = classify_peer_ip(parsed.hostname, allow_loopback=allow_loopback)
    if kind is None:
        raise Fault(403, f"拒绝连接非私网/Tailscale 地址：{parsed.hostname}")
    host_fmt = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    return f"{parsed.scheme}://{host_fmt}:{port}", kind


class PeerHTTPError(RuntimeError):
    def __init__(self, status: int, message: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message
        self.payload = payload or {}


class PeerReadTimeoutError(TimeoutError):
    """Raised when TCP connected and signed POST was sent, but waiting for response timed out."""


def peer_signed_post(
    endpoint_url: str,
    path: str,
    payload: dict[str, Any] | Callable[[], dict[str, Any]],
    *,
    node_id: str,
    ed25519_priv: Any,
    timeout: float = LAN_DIRECT_TIMEOUT,
    connect_timeout: float | None = None,
    read_timeout: float | None = None,
    allow_loopback: bool = False,
    ca_file: str | Path | None = None,
    tx_lock: threading.Lock | None = None,
    skip_if_tx_busy: bool = False,
) -> dict[str, Any]:
    """Send an Ed25519-signed POST request to a private peer endpoint with distinct connect/read timeouts."""
    base_url, _ = sanitize_peer_base_url(endpoint_url, allow_loopback=allow_loopback)
    parsed = urlsplit(base_url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    eff_connect = max(0.1, float(timeout if connect_timeout is None else connect_timeout))
    eff_read = max(0.1, float(timeout if read_timeout is None else read_timeout))

    if parsed.scheme == "https":
        ctx = ssl.create_default_context()
        if ca_file and Path(ca_file).is_file():
            ctx.load_verify_locations(cafile=str(ca_file))
        conn: http_client.HTTPConnection = http_client.HTTPSConnection(
            host,
            port,
            timeout=eff_connect,
            context=ctx,
        )
    else:
        conn = http_client.HTTPConnection(host, port, timeout=eff_connect)
    try:
        # Phase 1: fast TCP (+ TLS) connect using connect_timeout so unreachable virtual bridges fail fast.
        conn.connect()
        if conn.sock is not None:
            conn.sock.settimeout(eff_read)

        # Phase 2: build/encrypt payload & flush request bytes under short tx_lock (released BEFORE getresponse!).
        acquired = False
        if tx_lock is not None:
            if skip_if_tx_busy:
                if not tx_lock.acquire(blocking=False):
                    return {"ok": True, "skipped_busy": True}
                acquired = True
            else:
                tx_lock.acquire()
                acquired = True
        try:
            resolved_payload = payload() if callable(payload) else payload
            if resolved_payload is None:
                return {"ok": True, "skipped_busy": True}
            body = json.dumps(resolved_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Content-Length": str(len(body)),
                "Connection": "close",
            }
            headers.update(
                e2ee.sign_rendezvous_headers(
                    ed25519_priv,
                    node_id=node_id,
                    method="POST",
                    path=path,
                    body=body,
                )
            )
            try:
                conn.request("POST", path, body=body, headers=headers)
            except TimeoutError as exc:
                raise PeerReadTimeoutError(f"peer write timed out after {eff_read:.1f}s") from exc
        finally:
            if acquired and tx_lock is not None:
                tx_lock.release()

        # Phase 3: await response up to read_timeout without holding tx_lock (prevents AB-BA deadlocks).
        try:
            resp = conn.getresponse()
            status = resp.status
            raw = resp.read(MAX_PEER_BODY_BYTES + 1)
        except TimeoutError as exc:
            raise PeerReadTimeoutError(f"peer response timed out after {eff_read:.1f}s") from exc
        if 300 <= status < 400:
            raise PeerHTTPError(502, "unexpected redirect from peer endpoint")
        if len(raw) > MAX_PEER_BODY_BYTES:
            raise PeerHTTPError(502, "peer response too large")
        if status >= 400:
            try:
                err_obj = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                err_obj = {}
            msg = str(err_obj.get("error") or f"Peer HTTP {status}")
            raise PeerHTTPError(status, msg, err_obj)
        return json.loads(raw.decode("utf-8")) if raw else {}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def probe_peer_healthz(
    endpoint_url: str,
    *,
    timeout: float = LAN_DIRECT_TIMEOUT,
    allow_loopback: bool = False,
    ca_file: str | Path | None = None,
) -> dict[str, Any] | None:
    """Bounded GET /peer/healthz probe against a private peer endpoint (zero redirects)."""
    try:
        base_url, _ = sanitize_peer_base_url(endpoint_url, allow_loopback=allow_loopback)
    except Fault:
        return None
    parsed = urlsplit(base_url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    eff_timeout = max(0.05, float(timeout))
    if parsed.scheme == "https":
        ctx = ssl.create_default_context()
        if ca_file and Path(ca_file).is_file():
            ctx.load_verify_locations(cafile=str(ca_file))
        conn: http_client.HTTPConnection = http_client.HTTPSConnection(
            host,
            port,
            timeout=eff_timeout,
            context=ctx,
        )
    else:
        conn = http_client.HTTPConnection(host, port, timeout=eff_timeout)
    try:
        conn.request("GET", "/peer/healthz", headers={"Accept": "application/json", "Connection": "close"})
        resp = conn.getresponse()
        if not 200 <= resp.status < 300:
            return None
        raw = resp.read(32768 + 1)
        if len(raw) > 32768:
            return None
        parsed_body = json.loads(raw.decode("utf-8")) if raw else {}
        return parsed_body if isinstance(parsed_body, dict) and parsed_body.get("ok") else None
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _sanitize_endpoints_list(
    raw: Any,
    *,
    allow_loopback: bool = True,
    max_items: int = MAX_CANDIDATE_ENDPOINTS,
) -> list[dict[str, Any]]:
    """Strictly validate candidate peer endpoints (binding url host/port to host and private/Tailscale IPs)."""
    if not isinstance(raw, list):
        return []
    cap = max(1, min(int(max_items), 16))
    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for item in raw[:32]:
        if len(out) >= cap:
            break
        if isinstance(item, dict):
            url = str(item.get("url") or "").strip()[:256]
            host = str(item.get("host") or item.get("ip") or "").strip()[:128]
            raw_port = item.get("port")
            explicit_port: int | None = None
            if raw_port not in (None, ""):
                try:
                    if isinstance(raw_port, bool):
                        continue
                    explicit_port = int(raw_port)
                except (TypeError, ValueError):
                    continue
                if not 1 <= explicit_port <= 65535:
                    continue

            scheme = "http"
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
                    # Reject mismatched host vs url (SSRF smuggling attempt).
                    continue
                try:
                    url_port = parsed.port
                except ValueError:
                    continue
                if explicit_port is not None and url_port is not None and explicit_port != url_port:
                    continue
                scheme = parsed.scheme
                host = url_host
                port = url_port or explicit_port or (443 if scheme == "https" else 80)
            elif host:
                port = explicit_port if explicit_port is not None else DEFAULT_PEER_PORT
            else:
                continue

            if not 1 <= port <= 65535:
                continue
            inferred_kind = _classify_endpoint_kind(
                {"kind": item.get("kind"), "host": host},
                allow_loopback=allow_loopback,
            )
            if inferred_kind is None:
                continue
            host_fmt = f"[{host}]" if ":" in host else host
            rebuilt_url = f"{scheme}://{host_fmt}:{port}"
            if rebuilt_url in seen_urls:
                continue
            seen_urls.add(rebuilt_url)
            out.append({"kind": inferred_kind, "host": host, "port": port, "url": rebuilt_url})
    return out


# ---------------------------------------------------------------------------
# In-Memory Direct Pairing Room Registry (with 5-failure auto-destruction)
# ---------------------------------------------------------------------------

class PeerPairingRoomStore:
    """Thread-safe local pairing room registry for zero-server LAN/Tailscale pairing."""

    def __init__(
        self,
        *,
        max_join_failures: int = MAX_PAIR_JOIN_FAILURES,
        rate_limit_window: float = PAIR_RATE_LIMIT_WINDOW_SECONDS,
    ) -> None:
        self._lock = threading.Lock()
        self._rooms: dict[str, dict[str, Any]] = {}
        self._rate_failures: dict[str, deque[float]] = {}
        self.max_join_failures = max(1, int(max_join_failures))
        self.rate_limit_window = max(1.0, float(rate_limit_window))

    def _prune_rate_locked(self, now: float) -> None:
        cutoff = now - self.rate_limit_window
        empty_keys: list[str] = []
        for key, bucket in self._rate_failures.items():
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if not bucket:
                empty_keys.append(key)
        for key in empty_keys:
            self._rate_failures.pop(key, None)

    def _is_rate_limited_locked(self, client_key: str, now: float) -> bool:
        if not client_key:
            return False
        self._prune_rate_locked(now)
        bucket = self._rate_failures.get(client_key)
        return bool(bucket and len(bucket) >= self.max_join_failures)

    def _record_client_failure_locked(self, client_key: str, now: float) -> None:
        if not client_key:
            return
        self._prune_rate_locked(now)
        bucket = self._rate_failures.setdefault(client_key, deque())
        bucket.append(now)

    def _prune_locked(self, now: float) -> None:
        stale = [
            code
            for code, room in self._rooms.items()
            if float(room["expires_at"]) <= now - 30.0
            or (room["status"] == "confirmed" and float(room["updated_at"]) <= now - 120.0)
        ]
        for code in stale:
            self._rooms.pop(code, None)

    def has_active_waiting_room(self, *, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._prune_locked(ts)
            return any(
                room["status"] == "waiting_peer" and float(room["expires_at"]) > ts
                for room in self._rooms.values()
            )

    def create_room(
        self,
        *,
        code: str,
        code_format: str,
        creator_node_id: str,
        creator_ed25519_pub: str,
        creator_x25519_pub: str,
        offer_signature: str,
        offer_expires_at: int | float | str,
        expires_epoch: float,
        display_name: str = "",
        form_id: str = "knight",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        endpoints: list[dict[str, Any]] | None = None,
        agent_card: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        norm_code = e2ee.normalize_room_code(code)
        clean_card = dict(agent_card) if isinstance(agent_card, dict) else {}
        room = {
            "room_code": norm_code,
            "code_format": code_format,
            "status": "waiting_peer",
            "creator_node_id": creator_node_id.strip().lower(),
            "creator_ed25519_pub": creator_ed25519_pub.strip().lower(),
            "creator_x25519_pub": creator_x25519_pub.strip().lower(),
            "creator_offer_sig": offer_signature.strip().lower(),
            "creator_offer_expires": offer_expires_at,
            "creator_display_name": (display_name or creator_node_id)[:80],
            "creator_form": (form_id or "knight")[:32],
            "creator_role_title": (role_title or "")[:80],
            "creator_visual_preset": (visual_preset or "")[:32],
            "creator_persona_meta": dict(persona_meta) if isinstance(persona_meta, dict) else {},
            "creator_endpoints": _sanitize_endpoints_list(endpoints or []),
            "creator_agent_card": clean_card,
            "creator_confirmed": False,
            "joiner_node_id": None,
            "joiner_ed25519_pub": None,
            "joiner_x25519_pub": None,
            "joiner_offer_sig": None,
            "joiner_offer_expires": None,
            "joiner_display_name": "",
            "joiner_form": "traveler",
            "joiner_role_title": "",
            "joiner_visual_preset": "",
            "joiner_persona_meta": {},
            "joiner_endpoints": [],
            "joiner_agent_card": {},
            "joiner_confirmed": False,
            "sas_fingerprint": None,
            "failed_attempts": 0,
            "created_at": ts,
            "expires_at": float(expires_epoch),
            "updated_at": ts,
        }
        with self._lock:
            self._prune_locked(ts)
            self._rooms[norm_code] = room
        return {
            "ok": True,
            "code": norm_code,
            "code_format": code_format,
            "status": "waiting_peer",
            "node_id": room["creator_node_id"],
            "expires_at": _iso_utc(float(expires_epoch)),
            "expires_epoch": int(expires_epoch),
            "ttl_seconds": max(1, int(round(float(expires_epoch) - ts))),
        }

    def _peer_view(self, room: dict[str, Any], caller_role: str) -> dict[str, Any] | None:
        if caller_role == "creator":
            if not room["joiner_node_id"]:
                return None
            view = {
                "node_id": room["joiner_node_id"],
                "display_name": room["joiner_display_name"],
                "form": room["joiner_form"],
                "role_title": room["joiner_role_title"],
                "visual_preset": room["joiner_visual_preset"],
                "persona_meta": dict(room["joiner_persona_meta"]),
                "ed25519_pub": room["joiner_ed25519_pub"],
                "x25519_pub": room["joiner_x25519_pub"],
                "offer_signature": room["joiner_offer_sig"],
                "offer_expires_at": room["joiner_offer_expires"],
                "endpoints": list(room["joiner_endpoints"]),
            }
            if isinstance(room.get("joiner_agent_card"), dict) and room["joiner_agent_card"]:
                view["agent_card"] = dict(room["joiner_agent_card"])
            return view
        view = {
            "node_id": room["creator_node_id"],
            "display_name": room["creator_display_name"],
            "form": room["creator_form"],
            "role_title": room["creator_role_title"],
            "visual_preset": room["creator_visual_preset"],
            "persona_meta": dict(room["creator_persona_meta"]),
            "ed25519_pub": room["creator_ed25519_pub"],
            "x25519_pub": room["creator_x25519_pub"],
            "offer_signature": room["creator_offer_sig"],
            "offer_expires_at": room["creator_offer_expires"],
            "endpoints": list(room["creator_endpoints"]),
        }
        if isinstance(room.get("creator_agent_card"), dict) and room["creator_agent_card"]:
            view["agent_card"] = dict(room["creator_agent_card"])
        return view

    def _record_wrong_code_failure_locked(self, ts: float) -> bool:
        """Increment failed attempts across all waiting rooms; destroy them once threshold is hit."""
        destroyed = False
        to_remove: list[str] = []
        for code_key, room in self._rooms.items():
            if room["status"] != "waiting_peer" or float(room["expires_at"]) <= ts:
                continue
            room["failed_attempts"] = int(room.get("failed_attempts", 0)) + 1
            room["updated_at"] = ts
            if room["failed_attempts"] >= self.max_join_failures:
                to_remove.append(code_key)
                destroyed = True
        for code_key in to_remove:
            self._rooms.pop(code_key, None)
        return destroyed

    def join_room(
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
        endpoints: list[dict[str, Any]] | None = None,
        agent_card: dict[str, Any] | None = None,
        client_key: str = "",
        now: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        clean_id = str(joiner_node_id or "").strip().lower()
        clean_pub = str(joiner_ed25519_pub or "").strip().lower()
        if not clean_id:
            return 400, {"error": "invalid node_id"}

        if client_key:
            with self._lock:
                self._prune_locked(ts)
                if self._is_rate_limited_locked(client_key, ts):
                    return 429, {"error": "too many failed pairing attempts; rate limited"}

        try:
            norm_code = e2ee.normalize_room_code(str(code or ""))
        except e2ee.E2EEError as exc:
            with self._lock:
                self._prune_locked(ts)
                self._record_client_failure_locked(client_key, ts)
                if self._record_wrong_code_failure_locked(ts):
                    return 429, {"error": "错误配对码次数过多，当前配对房间已自动销毁", "destroyed": True}
            return 400, {"error": str(exc)}

        if not e2ee.is_valid_room_code(norm_code):
            with self._lock:
                self._prune_locked(ts)
                self._record_client_failure_locked(client_key, ts)
                if self._record_wrong_code_failure_locked(ts):
                    return 429, {"error": "错误配对码次数过多，当前配对房间已自动销毁", "destroyed": True}
            return 400, {"error": "invalid pairing code format"}

        with self._lock:
            self._prune_locked(ts)
            room = self._rooms.get(norm_code)
            # SEC-P0-02 anti-enumeration: missing, expired, and already-claimed rooms MUST return
            # identical status (404) and message so an attacker cannot probe room lifecycle state.
            unavailable = False
            if room is None:
                unavailable = True
            elif float(room["expires_at"]) <= ts:
                room["status"] = "expired"
                self._rooms.pop(norm_code, None)
                unavailable = True
            elif room["status"] != "waiting_peer" or room["joiner_node_id"]:
                unavailable = True
            if unavailable:
                self._record_client_failure_locked(client_key, ts)
                if self._record_wrong_code_failure_locked(ts):
                    return 429, {"error": "错误配对码次数过多，当前配对房间已自动销毁", "destroyed": True}
                return 404, {"error": UNIFIED_PAIR_ERROR_MSG}
            if room["creator_node_id"] == clean_id or room["creator_ed25519_pub"] == clean_pub:
                self._record_client_failure_locked(client_key, ts)
                return 400, {"error": "cannot pair a node with itself"}

        # Verify joiner's signed X25519 offer outside the lock.
        try:
            verified = e2ee.verify_signed_key_offer(
                {
                    "node_id": clean_id,
                    "room_code": norm_code,
                    "ed25519_pub": clean_pub,
                    "x25519_pub": joiner_x25519_pub,
                    "expires_at": offer_expires_at,
                    "signature": offer_signature,
                },
                expected_room_code=norm_code,
                expected_node_id=clean_id,
                expected_ed25519_pub=clean_pub,
                now=ts,
            )
        except e2ee.E2EEError as exc:
            return 400, {"error": f"invalid joiner key offer: {exc}"}

        clean_eps = _sanitize_endpoints_list(endpoints or [])
        clean_joiner_card = dict(agent_card) if isinstance(agent_card, dict) else {}
        with self._lock:
            room = self._rooms.get(norm_code)
            if room is None:
                return 404, {"error": UNIFIED_PAIR_ERROR_MSG}
            if float(room["expires_at"]) <= ts:
                self._rooms.pop(norm_code, None)
                return 404, {"error": UNIFIED_PAIR_ERROR_MSG}
            if room["status"] != "waiting_peer" or room["joiner_node_id"]:
                return 404, {"error": UNIFIED_PAIR_ERROR_MSG}

            sas = e2ee.compute_sas_fingerprint(
                room["creator_ed25519_pub"],
                verified["ed25519_pub"],
                room["creator_x25519_pub"],
                verified["x25519_pub"],
            )
            room["status"] = "peer_joined"
            room["joiner_node_id"] = clean_id
            room["joiner_ed25519_pub"] = verified["ed25519_pub"]
            room["joiner_x25519_pub"] = verified["x25519_pub"]
            room["joiner_offer_sig"] = verified["signature"]
            room["joiner_offer_expires"] = offer_expires_at
            room["joiner_display_name"] = (str(display_name or "").strip() or clean_id)[:80]
            room["joiner_form"] = (str(form_id or "traveler").strip().lower() or "traveler")[:32]
            room["joiner_role_title"] = str(role_title or "").strip()[:80]
            room["joiner_visual_preset"] = str(visual_preset or "").strip().lower()[:32]
            room["joiner_persona_meta"] = dict(persona_meta) if isinstance(persona_meta, dict) else {}
            room["joiner_endpoints"] = clean_eps
            room["joiner_agent_card"] = clean_joiner_card
            room["sas_fingerprint"] = sas
            room["updated_at"] = ts

            creator_info = self._peer_view(room, "joiner")
            return 200, {
                "ok": True,
                "code": norm_code,
                "status": "peer_joined",
                "sas_fingerprint": sas,
                "creator_confirmed": bool(room["creator_confirmed"]),
                "joiner_confirmed": False,
                "peer": creator_info,
                "creator": creator_info,
                "expires_at": _iso_utc(float(room["expires_at"])),
            }

    def query_or_confirm_room(
        self,
        *,
        code: str,
        caller_node_id: str,
        caller_ed25519_pub: str,
        confirm: bool = False,
        sas_fingerprint: str | None = None,
        client_key: str = "",
        now: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        if client_key:
            with self._lock:
                self._prune_locked(ts)
                if self._is_rate_limited_locked(client_key, ts):
                    return 429, {"error": "too many failed pairing attempts; rate limited"}
        try:
            norm_code = e2ee.normalize_room_code(str(code or ""))
        except e2ee.E2EEError as exc:
            with self._lock:
                self._record_client_failure_locked(client_key, ts)
                if client_key and self._record_wrong_code_failure_locked(ts):
                    return 429, {"error": "too many failed pairing attempts; rate limited", "destroyed": True}
            return 400, {"error": str(exc)}
        clean_id = str(caller_node_id or "").strip().lower()
        clean_pub = str(caller_ed25519_pub or "").strip().lower()
        with self._lock:
            self._prune_locked(ts)
            room = self._rooms.get(norm_code)
            role: str | None = None
            if room is not None:
                if clean_id == room["creator_node_id"] and clean_pub == room["creator_ed25519_pub"]:
                    role = "creator"
                elif room["joiner_node_id"] and clean_id == room["joiner_node_id"] and clean_pub == room["joiner_ed25519_pub"]:
                    role = "joiner"
            if room is None or role is None:
                # Anti-enumeration: identical status + body for missing room and unauthorized non-member.
                if client_key:
                    self._record_client_failure_locked(client_key, ts)
                    destroyed = self._record_wrong_code_failure_locked(ts)
                    if destroyed:
                        return 429, {"error": "too many failed pairing attempts; rate limited", "destroyed": True}
                return 403, {"error": UNIFIED_PAIR_ERROR_MSG}

            expired = float(room["expires_at"]) <= ts and room["status"] != "confirmed"
            if expired:
                room["status"] = "expired"
                room["updated_at"] = ts
                if confirm:
                    return 410, {"error": "pairing room expired"}
            elif confirm:
                if not room["joiner_node_id"] or room["status"] == "waiting_peer":
                    return 409, {"error": "cannot confirm before a peer has joined"}
                if sas_fingerprint and room["sas_fingerprint"] and str(sas_fingerprint).strip() != str(room["sas_fingerprint"]):
                    return 409, {"error": "SAS fingerprint mismatch"}
                if role == "creator":
                    room["creator_confirmed"] = True
                else:
                    room["joiner_confirmed"] = True
                if room["creator_confirmed"] and room["joiner_confirmed"]:
                    room["status"] = "confirmed"
                room["updated_at"] = ts

            peer = self._peer_view(room, role)
            return 200, {
                "ok": True,
                "code": norm_code,
                "role": role,
                "status": room["status"],
                "sas_fingerprint": room["sas_fingerprint"],
                "creator_confirmed": bool(room["creator_confirmed"]),
                "joiner_confirmed": bool(room["joiner_confirmed"]),
                "peer": peer,
                "expires_at": _iso_utc(float(room["expires_at"])),
            }

    def get_creator_room_status(self, code: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        try:
            norm_code = e2ee.normalize_room_code(str(code or ""))
        except e2ee.E2EEError:
            return None
        with self._lock:
            self._prune_locked(ts)
            room = self._rooms.get(norm_code)
            if room is None:
                return None
            expired = float(room["expires_at"]) <= ts and room["status"] != "confirmed"
            if expired:
                room["status"] = "expired"
            return {
                "ok": True,
                "code": norm_code,
                "role": "creator",
                "status": room["status"],
                "sas_fingerprint": room["sas_fingerprint"],
                "creator_confirmed": bool(room["creator_confirmed"]),
                "joiner_confirmed": bool(room["joiner_confirmed"]),
                "peer": self._peer_view(room, "creator"),
                "expires_at": _iso_utc(float(room["expires_at"])),
            }

    def confirm_as_creator(
        self,
        code: str,
        *,
        sas_fingerprint: str | None = None,
        now: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        try:
            norm_code = e2ee.normalize_room_code(str(code or ""))
        except e2ee.E2EEError as exc:
            return 400, {"error": str(exc)}
        with self._lock:
            room = self._rooms.get(norm_code)
            if room is None:
                return 404, {"error": "pairing room not found"}
            creator_id = room["creator_node_id"]
            creator_pub = room["creator_ed25519_pub"]
        return self.query_or_confirm_room(
            code=norm_code,
            caller_node_id=creator_id,
            caller_ed25519_pub=creator_pub,
            confirm=True,
            sas_fingerprint=sas_fingerprint,
            now=ts,
        )

    def remove_room(self, code: str) -> None:
        try:
            norm_code = e2ee.normalize_room_code(str(code or ""))
        except e2ee.E2EEError:
            return
        with self._lock:
            self._rooms.pop(norm_code, None)


# ---------------------------------------------------------------------------
# Private Peer HTTP Server (4 Minimal Endpoints, Rejects Public IPs with 403)
# ---------------------------------------------------------------------------

class _PeerEndpointHandler(BaseHTTPRequestHandler):
    server_version = "AvalonPeer/1.0"
    timeout = 65

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status: int, payload: dict[str, Any]) -> bool:
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)
            return True
        except (ConnectionError, TimeoutError):
            return False

    def _enforce_private_ip(self) -> bool:
        client_ip = str(self.client_address[0]) if self.client_address else ""
        if not is_allowed_private_peer_ip(client_ip):
            self._send_json(
                403,
                {"error": "forbidden: private LAN / Tailscale / loopback source IP required"},
            )
            return False
        # Block browser cross-site / DNS-rebinding requests carrying Origin or cross-site Sec-Fetch-Site.
        origin = str(self.headers.get("Origin", "") or "").strip()
        fetch_site = str(self.headers.get("Sec-Fetch-Site", "") or "").strip().lower()
        if origin or fetch_site == "cross-site":
            self._send_json(403, {"error": "forbidden: browser cross-origin request rejected"})
            return False
        return True

    def _read_body(self) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length"})
            return None
        if not 0 <= length <= MAX_PEER_BODY_BYTES:
            self._send_json(413, {"error": "request body too large"})
            return None
        return self.rfile.read(length) if length else b""

    def _authenticate_ed25519(self, method: str, path: str, body: bytes, query: str = "") -> tuple[str, str] | None:
        node_id = self.headers.get("X-Avalon-Node", "").strip().lower()
        pub_hex = self.headers.get("X-Avalon-PubKey", "").strip().lower()
        ts = self.headers.get("X-Avalon-Timestamp", "").strip()
        nonce = self.headers.get("X-Avalon-Nonce", "").strip()
        sig = self.headers.get("X-Avalon-Signature", "").strip().lower()
        srv: PeerEndpointServer = self.server  # type: ignore[assignment]
        if not e2ee.verify_rendezvous_request(
            node_id=node_id,
            pub_hex=pub_hex,
            timestamp_str=ts,
            signature_hex=sig,
            method=method,
            path=path,
            body=body,
            query=query,
            nonce=nonce,
            nonce_cache=getattr(srv, "nonce_cache", None),
            allow_legacy_v1=False,
        ):
            self._send_json(401, {"error": "peer Ed25519 authentication failed"})
            return None
        return node_id, pub_hex

    def do_GET(self):
        if not self._enforce_private_ip():
            return
        parsed = urlsplit(self.path)
        if parsed.path == "/peer/healthz":
            srv: PeerEndpointServer = self.server  # type: ignore[assignment]
            info = srv.local_identity_summary()
            return self._send_json(
                200,
                {
                    "ok": True,
                    "service": "avalon-peer-endpoint",
                    "node_id": info["node_id"],
                    "ed25519_pub": info["ed25519_pub"],
                    "peer_port": srv.server_port,
                    "pair_open": srv.rooms.has_active_waiting_room(),
                    "version": 1,
                },
            )
        return self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if not self._enforce_private_ip():
            return
        parsed = urlsplit(self.path)
        path = parsed.path
        if path not in {"/peer/pair/join", "/peer/pair/status", "/peer/envelope"}:
            return self._send_json(404, {"error": "not found"})

        raw = self._read_body()
        if raw is None:
            return
        auth = self._authenticate_ed25519("POST", path, raw, query=parsed.query)
        if auth is None:
            return
        caller_node_id, caller_pub = auth

        try:
            req = _loads_json_strict(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            return self._send_json(400, {"error": "invalid json"})
        if not isinstance(req, dict):
            return self._send_json(400, {"error": "json object required"})

        srv: PeerEndpointServer = self.server  # type: ignore[assignment]
        client_ip = str(self.client_address[0]) if self.client_address else ""

        if path == "/peer/pair/join":
            offer = req.get("offer") if isinstance(req.get("offer"), dict) else req
            code = req.get("code") or offer.get("room_code") or ""
            x25519_pub = offer.get("x25519_pub") or req.get("x25519_pub") or ""
            offer_sig = offer.get("signature") or req.get("offer_signature") or ""
            offer_exp = offer.get("expires_at") if offer.get("expires_at") is not None else req.get("offer_expires_at")
            if offer_exp is None:
                offer_exp = req.get("expires_at")
            status, result = srv.rooms.join_room(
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
                agent_card=req.get("agent_card") if isinstance(req.get("agent_card"), dict) else None,
                client_key=client_ip,
            )
            return self._send_json(status, result)

        if path == "/peer/pair/status":
            code = str(req.get("code") or "").strip()
            if not code:
                return self._send_json(400, {"error": "code required"})
            confirm = bool(req.get("confirm", False))
            sas_fp = req.get("sas_fingerprint")
            status, result = srv.rooms.query_or_confirm_room(
                code=code,
                caller_node_id=caller_node_id,
                caller_ed25519_pub=caller_pub,
                confirm=confirm,
                sas_fingerprint=str(sas_fp) if sas_fp else None,
                client_key=client_ip,
            )
            return self._send_json(status, result)

        if path == "/peer/envelope":
            envelope = req.get("envelope")
            if not isinstance(envelope, dict):
                return self._send_json(400, {"error": "envelope must be a JSON object"})
            env_from = str(envelope.get("from_node") or "").strip().lower()
            if env_from != caller_node_id:
                return self._send_json(403, {"error": "envelope from_node does not match authenticated node"})
            try:
                plaintext, _ = decrypt_from_peer(
                    srv.state_dir,
                    caller_node_id,
                    envelope,
                    expected_ed25519_pub=caller_pub,
                )
            except Fault as exc:
                return self._send_json(exc.status, {"error": str(exc)})
            except e2ee.ReplayError as exc:
                return self._send_json(409, {"error": f"replay rejected: {exc}"})
            except e2ee.SignatureError as exc:
                return self._send_json(403, {"error": str(exc)})
            except e2ee.E2EEError as exc:
                return self._send_json(400, {"error": f"E2EE decrypt failed: {exc}"})

            src_transport = classify_transport_for_ip(client_ip)
            inline_reply = None
            if srv.envelope_handler is not None:
                try:
                    inline_reply = srv.envelope_handler(
                        caller_node_id,
                        plaintext,
                        envelope,
                        src_transport,
                        client_ip,
                        True,
                    )
                except Exception:
                    inline_reply = None

            resp_body: dict[str, Any] = {"ok": True, "accepted": True, "transport": src_transport}
            if isinstance(inline_reply, dict):
                tx_lock = _tx_lock_for(srv.state_dir, caller_node_id)
                with tx_lock:
                    try:
                        reply_env, _ = encrypt_for_peer(srv.state_dir, caller_node_id, inline_reply)
                        resp_body["reply_envelope"] = reply_env
                        _mark_priority_tx(srv.state_dir, caller_node_id)
                    except Exception:
                        pass
                sent_ok = self._send_json(200, resp_body)
            else:
                sent_ok = self._send_json(200, resp_body)
            # If the caller disconnected early while waiting for a slow node_command,
            # push the signed node_reply back asynchronously over NodeTransport!
            if (not sent_ok) and isinstance(inline_reply, dict) and inline_reply.get("type") == "node_reply":
                relay_srv = getattr(srv.envelope_handler, "__self__", None)
                transport = getattr(relay_srv, "node_transport", None) if relay_srv is not None else None
                if transport is not None:
                    def _push_async_reply(target_id: str, reply_payload: dict[str, Any]) -> None:
                        try:
                            transport.send_envelope(target_id, reply_payload)
                        except Exception:
                            pass

                    threading.Thread(
                        target=_push_async_reply,
                        args=(caller_node_id, inline_reply),
                        name=f"peer-async-reply-{caller_node_id[:12]}",
                        daemon=True,
                    ).start()
            return


class PeerEndpointServer(ExclusiveTCPServerMixin, ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        state_dir: str | Path,
        local_identity_fn: Callable[[], dict[str, str]],
        envelope_handler: Callable[[str, bytes, dict[str, Any], str, str, bool], dict[str, Any] | None] | None = None,
        rooms: PeerPairingRoomStore | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self._local_identity_fn = local_identity_fn
        self.envelope_handler = envelope_handler
        self.rooms = rooms or PeerPairingRoomStore()
        self.nonce_cache = e2ee.RequestNonceCache()
        self._thread: threading.Thread | None = None
        self._running = False
        super().__init__(address, _PeerEndpointHandler)

    def local_identity_summary(self) -> dict[str, str]:
        return self._local_identity_fn()

    @property
    def running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def start_background(self) -> None:
        if self.running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self.serve_forever,
            name=f"avalon-peer-endpoint-{self.server_port}",
            daemon=True,
        )
        self._thread.start()

    def stop_background(self, timeout: float = 3.0) -> None:
        was_running = self._running
        self._running = False
        try:
            if was_running:
                self.shutdown()
        except Exception:
            pass
        try:
            self.server_close()
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None


# ---------------------------------------------------------------------------
# Private LAN UDP Discovery Service (UDP 8769 — NEVER broadcasts room codes!)
# ---------------------------------------------------------------------------

class LanDiscoveryService:
    """Lightweight UDP 8769 LAN discovery for zero-config short-code pairing."""

    def __init__(
        self,
        *,
        port: int = DEFAULT_UDP_DISCOVERY_PORT,
        bind_host: str = "0.0.0.0",
        node_id_fn: Callable[[], str],
        peer_port_fn: Callable[[], int],
        pair_open_fn: Callable[[], bool],
    ) -> None:
        self.port = int(port)
        self.bind_host = bind_host
        self._node_id_fn = node_id_fn
        self._peer_port_fn = peer_port_fn
        self._pair_open_fn = pair_open_fn
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.running = False
        self.bound_port = 0
        self.last_error: str | None = None
        self._udp_rate: dict[str, float] = {}

    def start(self) -> bool:
        if self.running and self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind((self.bind_host, self.port))
            sock.settimeout(0.5)
            self._join_physical_multicast(sock)
            self._sock = sock
            self.bound_port = int(sock.getsockname()[1])
            self.running = True
            self.last_error = None
            self._thread = threading.Thread(
                target=self._serve_loop,
                name=f"avalon-lan-udp-{self.bound_port}",
                daemon=True,
            )
            self._thread.start()
            return True
        except OSError as exc:
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None
            self.running = False
            self.bound_port = 0
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self.running = False
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def _join_physical_multicast(self, sock: socket.socket) -> None:
        """Best-effort join LAN discovery multicast group on real physical LAN interfaces only."""
        if self.bind_host not in {"0.0.0.0", ""}:
            return
        try:
            from . import node_federation

            phys_ifaces = node_federation.enumerate_physical_lan_interfaces()
        except Exception:
            phys_ifaces = []
        group_bytes = socket.inet_aton(LAN_DISCOVERY_MULTICAST_GROUP)
        joined = False
        for iface in phys_ifaces[:8]:
            ip_str = str(iface.get("ip") or "").strip()
            if not ip_str or is_virtual_bridge_ipv4(ip_str):
                continue
            try:
                mreq = struct.pack("4s4s", group_bytes, socket.inet_aton(ip_str))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                joined = True
            except OSError:
                continue
        if not joined:
            try:
                mreq = struct.pack("4s4s", group_bytes, socket.inet_aton("0.0.0.0"))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            except OSError:
                pass

    def build_announcement(self, *, nonce: str = "") -> dict[str, Any]:
        """Build privacy-safe discovery payload (strictly NO room codes or hashes)."""
        payload: dict[str, Any] = {
            "service": DISCOVERY_SERVICE_TAG,
            "node_id": str(self._node_id_fn() or ""),
            "peer_port": int(self._peer_port_fn() or 0),
            "pair_open": bool(self._pair_open_fn()),
        }
        if isinstance(nonce, str) and nonce.strip():
            payload["nonce"] = nonce.strip()[:32]
        return payload

    def _serve_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            peer_ip = addr[0] if addr else ""
            peer_src_port = addr[1] if (addr and len(addr) > 1) else 0
            if not peer_src_port or not is_allowed_private_peer_ip(peer_ip):
                continue
            if peer_ip.endswith(".255") or peer_ip == "255.255.255.255":
                continue
            # Remain completely silent unless an active pairing room is open.
            if not bool(self._pair_open_fn()):
                continue
            now_mono = time.monotonic()
            ip_hits = self._udp_rate.get(peer_ip)
            if not isinstance(ip_hits, list):
                ip_hits = []
            ip_hits = [t for t in ip_hits if now_mono - t < 2.0]
            if len(ip_hits) >= 8:
                self._udp_rate[peer_ip] = ip_hits
                continue
            ip_hits.append(now_mono)
            self._udp_rate[peer_ip] = ip_hits
            if len(self._udp_rate) > 256:
                self._udp_rate = {
                    k: v for k, v in self._udp_rate.items()
                    if isinstance(v, list) and v and now_mono - v[-1] < 10.0
                }
            try:
                msg = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(msg, dict) or msg.get("service") != DISCOVERY_SERVICE_TAG:
                continue
            if msg.get("op") != "discover":
                continue
            local_id = str(self._node_id_fn() or "")
            if msg.get("from_node") and str(msg.get("from_node")) == local_id:
                continue
            peer_port = int(self._peer_port_fn() or 0)
            if peer_port <= 0:
                continue
            raw_nonce = msg.get("nonce")
            reply = self.build_announcement(nonce=raw_nonce if isinstance(raw_nonce, str) else "")
            reply["op"] = "announce"
            try:
                sock.sendto(json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), addr)
            except OSError:
                continue


def _filter_physical_lan_interfaces(
    local_lan_ips: list[str] | None = None,
    local_lan_interfaces: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Select real physical LAN interfaces, excluding Docker/WSL/Hyper-V/VM/Proxy/Tailscale virtual interfaces."""
    from . import node_federation

    candidates: list[dict[str, Any]] = []
    if local_lan_interfaces is not None:
        raw_ifaces = list(local_lan_interfaces)
    elif local_lan_ips is None:
        raw_ifaces = node_federation.enumerate_physical_lan_interfaces()
    else:
        raw_ifaces = [
            {
                "ip": str(ip).strip(),
                "kind": node_federation.classify_ipv4(str(ip).strip()) or "",
                "prefixlen": 24,
                "is_virtual": is_virtual_bridge_ipv4(str(ip).strip()),
            }
            for ip in local_lan_ips
            if isinstance(ip, str) and ip.strip()
        ]

    seen: set[str] = set()
    for entry in raw_ifaces:
        if not isinstance(entry, dict):
            continue
        ip_str = str(entry.get("ip") or "").strip()
        if not ip_str or ip_str in seen:
            continue
        kind = classify_peer_ip(ip_str, allow_loopback=False)
        if kind != "lan":
            # Strictly exclude Tailscale TUN (100.64.0.0/10), loopback, link-local, public IPs
            continue
        if bool(entry.get("is_virtual")) or is_virtual_bridge_ipv4(ip_str):
            continue
        ifname = str(entry.get("interface") or "")
        desc = str(entry.get("description") or "")
        if ifname or desc:
            is_virt, _ = node_federation.classify_interface_virtual(ifname, desc, ip_str)
            if is_virt:
                continue
        raw_prefix = entry.get("prefixlen", 24)
        try:
            prefixlen = max(8, min(int(raw_prefix), 32))
        except (TypeError, ValueError):
            prefixlen = 24
        bcast = str(entry.get("broadcast") or "").strip()
        if not bcast:
            try:
                bcast = str(ipaddress.IPv4Network(f"{ip_str}/{prefixlen}", strict=False).broadcast_address)
            except ValueError:
                bcast = ""
        seen.add(ip_str)
        candidates.append({
            "ip": ip_str,
            "interface": ifname,
            "prefixlen": prefixlen,
            "broadcast": bcast,
        })
    return candidates


def _directed_broadcast_targets(
    local_lan_ips: list[str],
    *,
    include_loopback: bool = False,
    local_lan_interfaces: list[dict[str, Any]] | None = None,
) -> list[str]:
    targets: list[str] = ["255.255.255.255"]
    phys = _filter_physical_lan_interfaces(local_lan_ips, local_lan_interfaces=local_lan_interfaces)
    for iface in phys:
        prefixlen = int(iface.get("prefixlen") or 24)
        bcast = str(iface.get("broadcast") or "").strip()
        # Avoid flooding huge /16 or /8 subnets with directed broadcasts
        if bcast and prefixlen >= 22 and bcast not in targets:
            targets.append(bcast)
    if include_loopback and "127.0.0.1" not in targets:
        targets.append("127.0.0.1")
    return targets


def discover_lan_pairing_peers(
    *,
    local_node_id: str,
    local_lan_ips: list[str] | None = None,
    local_lan_interfaces: list[dict[str, Any]] | None = None,
    discovery_port: int = DEFAULT_UDP_DISCOVERY_PORT,
    timeout: float = 1.2,
    include_loopback: bool = False,
    only_pair_open: bool = True,
) -> list[dict[str, Any]]:
    """Probe real physical LAN interfaces via per-NIC multicast + directed broadcast and collect private peers."""
    nonce = secrets.token_hex(8)
    probe = json.dumps(
        {
            "service": DISCOVERY_SERVICE_TAG,
            "op": "discover",
            "nonce": nonce,
            "from_node": local_node_id,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    found: dict[str, dict[str, Any]] = {}
    phys_ifaces = _filter_physical_lan_interfaces(local_lan_ips, local_lan_interfaces=local_lan_interfaces)
    targets = _directed_broadcast_targets(
        local_lan_ips if local_lan_ips is not None else [item["ip"] for item in phys_ifaces],
        include_loopback=include_loopback,
        local_lan_interfaces=phys_ifaces,
    )
    sockets: list[socket.socket] = []
    try:
        # 1. Per-physical-NIC sockets: bind source IP explicitly so Windows/Linux TUN/virtual bridges cannot hijack LAN probes.
        for iface in phys_ifaces[:6]:
            nic_ip = iface["ip"]
            prefixlen = int(iface.get("prefixlen") or 24)
            bcast = str(iface.get("broadcast") or "").strip()
            nic_sock: socket.socket | None = None
            try:
                nic_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                if hasattr(socket, "SO_BROADCAST"):
                    nic_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                nic_sock.bind((nic_ip, 0))
                nic_sock.setblocking(False)
                # Explicit multicast interface binding + TTL=1 (link-local only)
                try:
                    nic_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(nic_ip))
                    nic_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("b", 1))
                    nic_sock.sendto(probe, (LAN_DISCOVERY_MULTICAST_GROUP, int(discovery_port)))
                except OSError:
                    pass
                if bcast and prefixlen >= 22:
                    try:
                        nic_sock.sendto(probe, (bcast, int(discovery_port)))
                    except OSError:
                        pass
                sockets.append(nic_sock)
            except OSError:
                if nic_sock is not None:
                    try:
                        nic_sock.close()
                    except OSError:
                        pass

        # 2. General wildcard socket for limited broadcast (and loopback in local/test mode).
        gen_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if hasattr(socket, "SO_BROADCAST"):
            gen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        gen_sock.bind(("0.0.0.0", 0))
        gen_sock.setblocking(False)
        for target_ip in targets:
            try:
                gen_sock.sendto(probe, (target_ip, int(discovery_port)))
            except OSError:
                continue
        sockets.append(gen_sock)

        deadline = time.monotonic() + max(0.15, float(timeout))
        while time.monotonic() < deadline and len(found) < MAX_CANDIDATE_ENDPOINTS and sockets:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                readable, _, _ = select.select(sockets, [], [], min(0.15, remaining))
            except (OSError, ValueError):
                break
            for rsock in readable:
                try:
                    raw, addr = rsock.recvfrom(2048)
                except OSError:
                    continue
                peer_ip = addr[0] if addr else ""
                kind = classify_peer_ip(peer_ip, allow_loopback=include_loopback)
                if kind is None:
                    continue
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(msg, dict) or msg.get("service") != DISCOVERY_SERVICE_TAG:
                    continue
                if not isinstance(msg.get("nonce"), str) or msg.get("nonce") != nonce:
                    continue
                node_id = str(msg.get("node_id") or "").strip().lower()
                if not node_id or node_id == local_node_id:
                    continue
                try:
                    peer_port = int(msg.get("peer_port") or 0)
                except (TypeError, ValueError):
                    continue
                if not 1 <= peer_port <= 65535:
                    continue
                pair_open = bool(msg.get("pair_open", False))
                if only_pair_open and not pair_open:
                    continue
                if peer_ip in found:
                    continue
                found[peer_ip] = {
                    "node_id": node_id,
                    "host": peer_ip,
                    "port": peer_port,
                    "kind": kind,
                    "url": f"http://{peer_ip}:{peer_port}",
                    "pair_open": pair_open,
                }
    except OSError:
        return []
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass
    result = list(found.values())
    result.sort(key=lambda item: (0 if item["kind"] == "lan" else 1, item["host"], item["port"]))
    return result


# ---------------------------------------------------------------------------
# Endpoint Health Scoring, EWMA RTT, Circuit Breaker & Happy Eyeballs Precheck
# ---------------------------------------------------------------------------

_ROUTE_BASE_HEALTH_SCORE: dict[str, int] = {
    "tailscale_direct": 100,
    "tailscale_p2p": 100,
    "lan_direct": 100,
    "tailscale_peer_relay": 85,
    "tailscale_derp": 72,
    "e2ee_relay": 68,
    "local": 100,
}


class EndpointHealthTracker:
    """Thread-safe EWMA RTT, sliding success rate, failure circuit breaker, and direct-upgrade hysteresis."""

    def __init__(
        self,
        *,
        ewma_alpha: float = EWMA_ALPHA,
        failure_threshold: int = CIRCUIT_FAILURE_THRESHOLD,
        cooldown_schedule: tuple[float, ...] = CIRCUIT_COOLDOWN_SCHEDULE,
        hysteresis_successes: int = HYSTERESIS_UPGRADE_SUCCESSES,
    ) -> None:
        self._lock = threading.RLock()
        self.ewma_alpha = max(0.05, min(float(ewma_alpha), 0.95))
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_schedule = tuple(max(0.1, float(x)) for x in (cooldown_schedule or CIRCUIT_COOLDOWN_SCHEDULE))
        self.hysteresis_successes = max(1, int(hysteresis_successes))
        # peer_id -> endpoint_url -> stats dict
        self._endpoints: dict[str, dict[str, dict[str, Any]]] = {}
        # peer_id -> peer-level tracking (active route, direct upgrade streak)
        self._peers: dict[str, dict[str, Any]] = {}

    def _norm_peer(self, peer_node_id: str) -> str:
        return str(peer_node_id or "").strip().lower()

    def _norm_url(self, endpoint_url: str) -> str:
        return str(endpoint_url or "").strip().rstrip("/")

    def _get_or_create_ep_locked(self, peer_key: str, ep_key: str) -> dict[str, Any]:
        peer_eps = self._endpoints.setdefault(peer_key, {})
        st = peer_eps.get(ep_key)
        if st is None:
            st = {
                "url": ep_key,
                "route_kind": "",
                "ewma_rtt_ms": None,
                "outcomes": deque(maxlen=10),
                "consecutive_failures": 0,
                "cooldown_until": 0.0,
                "last_error": "",
                "last_success_mono": 0.0,
                "last_failure_mono": 0.0,
            }
            peer_eps[ep_key] = st
        return st

    def _get_or_create_peer_locked(self, peer_key: str) -> dict[str, Any]:
        st = self._peers.get(peer_key)
        if st is None:
            st = {
                "route_kind": "",
                "last_endpoint": "",
                "direct_upgrade_streak": 0,
                "direct_upgrade_candidate": "",
            }
            self._peers[peer_key] = st
        return st

    def record_success(
        self,
        peer_node_id: str,
        endpoint_url: str,
        *,
        route_kind: str = "",
        rtt_ms: float | None = None,
        now_mono: float | None = None,
    ) -> None:
        peer_key = self._norm_peer(peer_node_id)
        ep_key = self._norm_url(endpoint_url)
        if not peer_key or not ep_key:
            return
        ts = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            ep = self._get_or_create_ep_locked(peer_key, ep_key)
            if route_kind:
                ep["route_kind"] = str(route_kind).strip().lower()
            if rtt_ms is not None and math.isfinite(float(rtt_ms)) and float(rtt_ms) >= 0.0:
                val = float(rtt_ms)
                prev = ep["ewma_rtt_ms"]
                ep["ewma_rtt_ms"] = val if prev is None else (self.ewma_alpha * val + (1.0 - self.ewma_alpha) * float(prev))
            ep["outcomes"].append(True)
            ep["consecutive_failures"] = 0
            ep["cooldown_until"] = 0.0
            ep["last_error"] = ""
            ep["last_success_mono"] = ts

            pst = self._get_or_create_peer_locked(peer_key)
            if route_kind:
                pst["route_kind"] = str(route_kind).strip().lower()
            pst["last_endpoint"] = ep_key

    def record_failure(
        self,
        peer_node_id: str,
        endpoint_url: str,
        *,
        route_kind: str = "",
        error: str = "",
        now_mono: float | None = None,
    ) -> bool:
        """Record an endpoint failure and return True if the circuit breaker is now open."""
        peer_key = self._norm_peer(peer_node_id)
        ep_key = self._norm_url(endpoint_url)
        if not peer_key or not ep_key:
            return False
        ts = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            ep = self._get_or_create_ep_locked(peer_key, ep_key)
            if route_kind:
                ep["route_kind"] = str(route_kind).strip().lower()
            ep["outcomes"].append(False)
            ep["consecutive_failures"] = int(ep["consecutive_failures"]) + 1
            ep["last_error"] = str(error or "error")[:120]
            ep["last_failure_mono"] = ts
            if ep["consecutive_failures"] >= self.failure_threshold:
                idx = min(ep["consecutive_failures"] - self.failure_threshold, len(self.cooldown_schedule) - 1)
                cooldown = self.cooldown_schedule[idx]
                ep["cooldown_until"] = ts + cooldown
                return True
            return False

    def is_circuit_open(
        self,
        peer_node_id: str,
        endpoint_url: str,
        *,
        now_mono: float | None = None,
    ) -> bool:
        return self.cooldown_remaining(peer_node_id, endpoint_url, now_mono=now_mono) > 0.0

    def cooldown_remaining(
        self,
        peer_node_id: str,
        endpoint_url: str,
        *,
        now_mono: float | None = None,
    ) -> float:
        peer_key = self._norm_peer(peer_node_id)
        ep_key = self._norm_url(endpoint_url)
        if not peer_key or not ep_key:
            return 0.0
        ts = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            ep = self._endpoints.get(peer_key, {}).get(ep_key)
            if ep is None:
                return 0.0
            until = float(ep.get("cooldown_until") or 0.0)
            return max(0.0, until - ts)

    def record_direct_upgrade_probe(
        self,
        peer_node_id: str,
        endpoint_url: str,
        *,
        ok: bool,
        route_kind: str = "lan_direct",
        rtt_ms: float | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        """Hysteresis state machine for upgrading a peer from e2ee_relay back to direct LAN/Tailscale."""
        peer_key = self._norm_peer(peer_node_id)
        ep_key = self._norm_url(endpoint_url)
        if not peer_key:
            return {"should_upgrade": False, "streak": 0, "endpoint": ep_key, "route_kind": route_kind}
        with self._lock:
            pst = self._get_or_create_peer_locked(peer_key)
            if ok and ep_key:
                self.record_success(peer_key, ep_key, route_kind=route_kind, rtt_ms=rtt_ms, now_mono=now_mono)
                if pst["direct_upgrade_candidate"] == ep_key:
                    pst["direct_upgrade_streak"] = int(pst["direct_upgrade_streak"]) + 1
                else:
                    pst["direct_upgrade_candidate"] = ep_key
                    pst["direct_upgrade_streak"] = 1
                streak = int(pst["direct_upgrade_streak"])
                should_upgrade = streak >= self.hysteresis_successes
                return {
                    "should_upgrade": should_upgrade,
                    "streak": streak,
                    "required_streak": self.hysteresis_successes,
                    "endpoint": ep_key,
                    "route_kind": route_kind,
                    "rtt_ms": rtt_ms,
                }
            if ep_key:
                self.record_failure(peer_key, ep_key, route_kind=route_kind, error="upgrade_probe_failed", now_mono=now_mono)
            pst["direct_upgrade_streak"] = 0
            pst["direct_upgrade_candidate"] = ""
            return {
                "should_upgrade": False,
                "streak": 0,
                "required_streak": self.hysteresis_successes,
                "endpoint": ep_key,
                "route_kind": route_kind,
                "rtt_ms": rtt_ms,
            }

    def reset_direct_upgrade_streak(self, peer_node_id: str) -> None:
        peer_key = self._norm_peer(peer_node_id)
        with self._lock:
            pst = self._peers.get(peer_key)
            if pst is not None:
                pst["direct_upgrade_streak"] = 0
                pst["direct_upgrade_candidate"] = ""

    def reset_cooldowns(self, peer_node_id: str | None = None) -> None:
        with self._lock:
            targets = [self._norm_peer(peer_node_id)] if peer_node_id else list(self._endpoints.keys())
            for peer_key in targets:
                for ep in self._endpoints.get(peer_key, {}).values():
                    ep["cooldown_until"] = 0.0
                    ep["consecutive_failures"] = 0

    def forget_peer(self, peer_node_id: str) -> None:
        peer_key = self._norm_peer(peer_node_id)
        with self._lock:
            self._endpoints.pop(peer_key, None)
            self._peers.pop(peer_key, None)

    def get_peer_health(
        self,
        peer_node_id: str,
        *,
        active_transport: str = "",
        last_seen: float | None = None,
        now_epoch: float | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        peer_key = self._norm_peer(peer_node_id)
        ts_mono = time.monotonic() if now_mono is None else float(now_mono)
        ts_epoch = time.time() if now_epoch is None else float(now_epoch)
        with self._lock:
            pst = self._peers.get(peer_key, {})
            eps_map = self._endpoints.get(peer_key, {})
            route_kind = str(active_transport or pst.get("route_kind") or "").strip().lower()
            last_ep_url = str(pst.get("last_endpoint") or "")
            primary_ep = eps_map.get(last_ep_url)
            if primary_ep is None and eps_map:
                # Prefer an endpoint with non-None EWMA or the most recently succeeded endpoint
                primary_ep = max(
                    eps_map.values(),
                    key=lambda item: (float(item.get("last_success_mono") or 0.0), -int(item.get("consecutive_failures") or 0)),
                )

            ewma_rtt_ms: float | None = None
            all_outcomes: list[bool] = []
            max_failures = 0
            last_error = ""
            ep_summaries: list[dict[str, Any]] = []
            open_count = 0
            for ep in eps_map.values():
                outcomes = list(ep["outcomes"])
                all_outcomes.extend(outcomes)
                ep_open = max(0.0, float(ep.get("cooldown_until") or 0.0) - ts_mono) > 0.0
                if ep_open:
                    open_count += 1
                if int(ep.get("consecutive_failures") or 0) > max_failures:
                    max_failures = int(ep.get("consecutive_failures") or 0)
                    last_error = str(ep.get("last_error") or "")
                ep_ewma = ep.get("ewma_rtt_ms")
                ep_summaries.append({
                    "url": ep["url"],
                    "route_kind": ep["route_kind"],
                    "ewma_rtt_ms": round(float(ep_ewma), 2) if ep_ewma is not None else None,
                    "success_rate": round(sum(1 for x in outcomes if x) / len(outcomes), 3) if outcomes else 1.0,
                    "consecutive_failures": int(ep.get("consecutive_failures") or 0),
                    "circuit_open": ep_open,
                    "cooldown_remaining_s": round(max(0.0, float(ep.get("cooldown_until") or 0.0) - ts_mono), 2),
                })

            if primary_ep is not None and primary_ep.get("ewma_rtt_ms") is not None:
                ewma_rtt_ms = round(float(primary_ep["ewma_rtt_ms"]), 2)
                if not route_kind and primary_ep.get("route_kind"):
                    route_kind = str(primary_ep["route_kind"])

            success_rate = (
                (sum(1 for x in all_outcomes if x) / len(all_outcomes))
                if all_outcomes
                else 1.0
            )
            circuit_open = bool(eps_map) and (
                (primary_ep is not None and max(0.0, float(primary_ep.get("cooldown_until") or 0.0) - ts_mono) > 0.0)
                or open_count == len(eps_map)
            )

            base_score = float(_ROUTE_BASE_HEALTH_SCORE.get(route_kind, 65 if route_kind else 55))
            latency_penalty = 0.0
            if ewma_rtt_ms is not None and ewma_rtt_ms > 80.0:
                latency_penalty = min(25.0, (ewma_rtt_ms - 80.0) * 0.12)
            loss_penalty = (1.0 - success_rate) * 40.0
            circuit_penalty = 20.0 if circuit_open else 0.0
            # v3.5.0-rc2: Idle time MUST NOT deduct health points; only real transport failures,
            # open circuits, or high RTT degrade health_score.
            idle_seconds = 0.0
            if last_seen is not None and float(last_seen) > 0.0:
                idle_seconds = max(0.0, ts_epoch - float(last_seen))
            health_score = int(round(max(0.0, min(100.0, base_score - latency_penalty - loss_penalty - circuit_penalty))))

            return {
                "node_id": peer_key,
                "route_kind": route_kind or "unknown",
                "ewma_rtt_ms": ewma_rtt_ms,
                "health_score": health_score,
                "circuit_open": circuit_open,
                "success_rate": round(success_rate, 3),
                "consecutive_failures": max_failures,
                "last_error": last_error,
                "direct_upgrade_streak": int(pst.get("direct_upgrade_streak") or 0),
                "idle_seconds": round(idle_seconds, 1),
                "endpoints": ep_summaries,
            }

    def list_all_peer_health(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            peer_ids = set(self._peers.keys()) | set(self._endpoints.keys())
        return {pid: self.get_peer_health(pid) for pid in sorted(peer_ids)}


def happy_eyeballs_precheck(
    endpoints: list[dict[str, Any]],
    *,
    probe_fn: Callable[[str, float], Any] | None = None,
    stagger_seconds: float = HAPPY_EYEBALLS_STAGGER_SECONDS,
    timeout: float = LAN_DIRECT_TIMEOUT,
    allow_loopback: bool = False,
    ca_file: str | Path | None = None,
    health_tracker: EndpointHealthTracker | None = None,
    peer_node_id: str = "",
    max_workers: int = 4,
) -> dict[str, Any] | None:
    """Staggered Happy Eyeballs reachability precheck (stateless only; NEVER encrypts or consumes tx_seq!)."""
    candidates: list[tuple[dict[str, Any], str, str]] = []
    seen_urls: set[str] = set()
    for ep in endpoints or []:
        if not isinstance(ep, dict):
            continue
        ep_url, host = _endpoint_url_and_host(ep)
        norm_url = ep_url.rstrip("/")
        if not norm_url or norm_url in seen_urls:
            continue
        kind = _classify_endpoint_kind(ep, allow_loopback=allow_loopback)
        if kind is None:
            continue
        seen_urls.add(norm_url)
        candidates.append((ep, norm_url, kind))

    if not candidates:
        return None

    active_candidates: list[tuple[dict[str, Any], str, str]] = []
    skipped_open: list[tuple[float, tuple[dict[str, Any], str, str]]] = []
    for item in candidates:
        _, norm_url, _ = item
        if health_tracker is not None and peer_node_id and health_tracker.is_circuit_open(peer_node_id, norm_url):
            rem = health_tracker.cooldown_remaining(peer_node_id, norm_url)
            skipped_open.append((rem, item))
        else:
            active_candidates.append(item)

    # Half-open recovery: if every direct candidate is in circuit cooldown, probe the one closest to expiry.
    if not active_candidates and skipped_open:
        skipped_open.sort(key=lambda pair: pair[0])
        active_candidates = [skipped_open[0][1]]

    eff_timeout = max(0.08, float(timeout))
    eff_stagger = max(0.0, float(stagger_seconds))
    winner_event = threading.Event()
    winner_lock = threading.Lock()
    winner_box: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []

    def _probe_one(ep: dict[str, Any], norm_url: str, kind: str) -> None:
        if winner_event.is_set():
            return
        route_kind = "tailscale_direct" if kind == "tailscale" else "lan_direct"
        t0 = time.monotonic()
        ok = False
        probe_res: Any = None
        err_name = ""
        try:
            if probe_fn is not None:
                probe_res = probe_fn(norm_url, eff_timeout)
            else:
                probe_res = probe_peer_healthz(
                    norm_url,
                    timeout=eff_timeout,
                    allow_loopback=allow_loopback,
                    ca_file=ca_file,
                )
            ok = bool(probe_res)
        except Exception as exc:
            err_name = type(exc).__name__
            ok = False
        rtt_ms = round((time.monotonic() - t0) * 1000.0, 2)
        if health_tracker is not None and peer_node_id:
            if ok:
                health_tracker.record_success(peer_node_id, norm_url, route_kind=route_kind, rtt_ms=rtt_ms)
            else:
                health_tracker.record_failure(
                    peer_node_id,
                    norm_url,
                    route_kind=route_kind,
                    error=err_name or "precheck_failed",
                )
        with winner_lock:
            attempts.append({"url": norm_url, "kind": kind, "route_kind": route_kind, "ok": ok, "rtt_ms": rtt_ms})
            if ok and not winner_box:
                winner_box.append({
                    "endpoint": ep,
                    "url": norm_url,
                    "kind": kind,
                    "route_kind": route_kind,
                    "rtt_ms": rtt_ms,
                    "probe_result": probe_res,
                })
                winner_event.set()

    pool_size = max(1, min(int(max_workers), len(active_candidates)))
    executor = ThreadPoolExecutor(max_workers=pool_size, thread_name_prefix="avalon-he")
    futures = []
    try:
        for idx, (ep, norm_url, kind) in enumerate(active_candidates):
            if winner_event.is_set():
                break
            futures.append(executor.submit(_probe_one, ep, norm_url, kind))
            if idx + 1 < len(active_candidates) and eff_stagger > 0.0:
                if winner_event.wait(timeout=eff_stagger):
                    break

        # Wait until either a winner emerges or all launched probes finish (bounded by eff_timeout + margin).
        deadline = time.monotonic() + eff_timeout + 0.15
        while not winner_event.is_set():
            if all(f.done() for f in futures):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            winner_event.wait(timeout=min(0.05, remaining))
    finally:
        # Non-blocking shutdown so slow dead virtual bridges never stall the winning path.
        executor.shutdown(wait=False, cancel_futures=True)

    with winner_lock:
        if winner_box:
            res = dict(winner_box[0])
            res["attempts"] = list(attempts)
            return res
    return None


# ---------------------------------------------------------------------------
# Local Saber Sidecar Authenticated Call Helper (SEC-P0-05)
# ---------------------------------------------------------------------------

def _read_local_saber_token(state_dir: str | Path | None) -> str:
    """Read local Saber internal auth token (prefers `tokens/saber`, compatible with custom `owner_id`)."""
    from .federation_policy import read_local_saber_token

    return read_local_saber_token(state_dir)


def _call_local_saber_http(
    state_dir: str | Path | None,
    port: int,
    target_path: str,
    payload: dict[str, Any],
    *,
    timeout: float = 60.0,
    caller_tier: str = "",
    hop_count: int | None = None,
    visited_nodes: list[str] | tuple[str, ...] | None = None,
    caller_node_id: str = "",
) -> dict[str, Any]:
    """Send an authenticated loopback POST request to local Saber sidecar `:8779`."""
    from .gateway_bridge import sanitize_payload

    clean_port = int(port)
    if not 1 <= clean_port <= 65535:
        raise ValueError("invalid local saber port")
    body = json.dumps({} if payload is None else payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Host": f"127.0.0.1:{clean_port}",
        "Content-Length": str(len(body)),
        "Connection": "close",
    }
    token = _read_local_saber_token(state_dir)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if caller_tier:
        headers["X-Avalon-Trust-Tier"] = str(caller_tier).strip().lower()
    if hop_count is not None:
        headers["X-Avalon-Hop-Count"] = str(int(hop_count))
    if visited_nodes:
        clean_visited = [str(item).strip().lower() for item in visited_nodes if str(item or "").strip()]
        if clean_visited:
            headers["X-Avalon-Visited-Nodes"] = ",".join(clean_visited[:16])
    if caller_node_id:
        headers["X-Avalon-Caller-Node"] = str(caller_node_id).strip().lower()

    conn = http_client.HTTPConnection("127.0.0.1", clean_port, timeout=max(0.5, float(timeout)))
    try:
        conn.request("POST", target_path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(MAX_LOCAL_SABER_BODY_BYTES + 1)
        if 300 <= resp.status < 400:
            raise RuntimeError("unexpected redirect from local Saber sidecar")
        if len(raw) > MAX_LOCAL_SABER_BODY_BYTES:
            raise RuntimeError("local Saber sidecar response too large")
        if resp.status >= 400:
            raise RuntimeError(f"local Saber HTTP {resp.status}")
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        return sanitize_payload(parsed) if isinstance(parsed, dict) else {"reply": str(parsed)}
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Controlled Cross-Node Command Handlers (v3.6 Discussion & Vault Blob Fetch)
# ---------------------------------------------------------------------------

def register_command_handler(
    target: Any,
    kind: str,
    handler: Callable[..., Any] | None,
) -> None:
    """Register or remove a local command handler on a `NodeTransport` or Relay `server`."""
    clean_kind = str(kind or "").strip().lower()
    if clean_kind not in COMMAND_KINDS:
        raise Fault(400, f"不支持注册非受控跨机指令处理器：{kind!r}")
    if isinstance(target, NodeTransport):
        if handler is None:
            target.unregister_command_handler(clean_kind)
        else:
            target.register_command_handler(clean_kind, handler)
        return
    transport = getattr(target, "node_transport", None)
    if isinstance(transport, NodeTransport):
        if handler is None:
            transport.unregister_command_handler(clean_kind)
        else:
            transport.register_command_handler(clean_kind, handler)
        return
    handlers = getattr(target, "command_handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        setattr(target, "command_handlers", handlers)
    if handler is None:
        handlers.pop(clean_kind, None)
    else:
        if not callable(handler):
            raise Fault(400, "指令处理器必须为可调用对象")
        handlers[clean_kind] = handler


def _resolve_custom_command_handler(server: Any, kind: str) -> Callable[..., Any] | None:
    clean_kind = str(kind or "").strip().lower()
    transport = getattr(server, "node_transport", None)
    if transport is not None and hasattr(transport, "get_command_handler"):
        try:
            cb = transport.get_command_handler(clean_kind)
            if callable(cb):
                return cb
        except Exception:
            pass
    handlers = getattr(server, "command_handlers", None)
    if isinstance(handlers, dict):
        cb = handlers.get(clean_kind)
        if callable(cb):
            return cb
    for attr in (f"{clean_kind}_handler", f"handle_{clean_kind}"):
        cb = getattr(server, attr, None)
        if callable(cb):
            return cb
    return None


def _invoke_custom_command_handler(
    handler: Callable[..., Any],
    cmd_payload: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    try:
        sig = inspect.signature(handler)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if has_varargs or len(params) >= 2:
            res = handler(dict(cmd_payload), context)
        else:
            res = handler(dict(cmd_payload))
    except (TypeError, ValueError):
        res = handler(dict(cmd_payload), context)
    if isinstance(res, dict):
        return dict(res)
    return {"ok": True, "result": res}


def _check_shared_room_acl_for_peer(
    sync_eng: Any,
    peer_node_id: str,
    room_id: str,
    *,
    require_write: bool = False,
) -> tuple[bool, str]:
    clean_room = str(room_id or "").strip()
    if not clean_room:
        return False, "missing_room_id"
    if sync_eng is None:
        return False, "room_acl_denied"
    checker = getattr(sync_eng, "check_room_acl_access", None)
    if callable(checker):
        try:
            return checker(peer_node_id, clean_room, require_write=require_write)
        except Exception:
            return False, "room_acl_denied"
    try:
        acls = sync_eng.list_room_acl(peer_node_id, active_only=True)
    except Exception:
        return False, "room_acl_denied"
    matched = [a for a in acls if str(a.get("room_id") or "").strip() == clean_room]
    if not matched:
        return False, "room_acl_denied"
    if require_write and not any(str(a.get("access_mode") or "") == "read_write" for a in matched):
        return False, "room_acl_read_only"
    return True, ""


def _authorize_controlled_command_policy(
    server: Any,
    existing_peer: Any,
    kind: str,
    cmd_payload: dict[str, Any],
    *,
    from_node_id: str,
    eff_caller_tier: str,
    get_sync_engine_fn: Callable[[], Any],
) -> tuple[bool, str, str]:
    """Enforce dual-layer trust-tier & room-ACL policy for discussion_invite / discussion_message / vault_blob_fetch."""
    from . import node_federation

    peer_tier = existing_peer.trust_tier or node_federation.DEFAULT_TRUST_TIER
    is_owner_tier = (
        peer_tier == node_federation.TRUST_TIER_OWNER_SELF
        and eff_caller_tier == node_federation.TRUST_TIER_OWNER_SELF
    )

    if kind in {"discussion_invite", "discussion_message"}:
        if is_owner_tier:
            allowed_owner = any(
                node_federation.is_kind_allowed_for_node(existing_peer, cap)
                for cap in (kind, "roundtable", "sync_owner_full", "sync_shared_room")
            )
            if not allowed_owner:
                return (
                    False,
                    f"节点 {from_node_id} 未获授权执行 {kind} 指令",
                    f"{kind}_not_allowed",
                )
            return True, "", ""

        # external_peer: strictly requires shared-room capability + active read_write room ACL!
        has_cap = any(
            node_federation.is_kind_allowed_for_node(existing_peer, cap)
            for cap in (kind, "sync_shared_room", "roundtable")
        )
        if not has_cap:
            return (
                False,
                f"外部协作节点未获授权执行 {kind} 指令（当前信任级别：{eff_caller_tier}）",
                f"external_peer_{kind}_denied",
            )
        raw_tid = str(cmd_payload.get("thread_id") or "").strip()
        raw_rid = str(cmd_payload.get("room_id") or "").strip()
        if raw_tid and raw_rid and raw_tid != raw_rid:
            return (
                False,
                "外部协作节点请求中 room_id 与 thread_id 不一致，已拒绝",
                "room_id_thread_mismatch",
            )
        target_room = raw_rid or raw_tid
        eng = get_sync_engine_fn()
        acl_ok, acl_reason = _check_shared_room_acl_for_peer(
            eng,
            from_node_id,
            target_room,
            require_write=True,
        )
        if not acl_ok:
            return (
                False,
                f"外部协作节点仅可访问已授权共享讨论室（{acl_reason}）",
                acl_reason,
            )
        return True, "", ""

    if kind == "vault_blob_fetch":
        if is_owner_tier:
            allowed_owner = any(
                node_federation.is_kind_allowed_for_node(existing_peer, cap)
                for cap in (kind, "sync_owner_full", "handoff")
            )
            if not allowed_owner:
                return (
                    False,
                    f"节点 {from_node_id} 未获授权拉取 Vault 文件",
                    "vault_blob_fetch_not_allowed",
                )
            return True, "", ""

        # external_peer: strictly forbidden from pulling unauthorized owner_self private Vault blobs!
        has_cap = any(
            node_federation.is_kind_allowed_for_node(existing_peer, cap)
            for cap in (kind, "sync_shared_room", "handoff")
        )
        if not has_cap:
            return (
                False,
                f"外部协作节点严禁拉取未授权 Vault 文件（当前信任级别：{eff_caller_tier}）",
                "external_peer_vault_denied",
            )
        target_room = str(cmd_payload.get("room_id") or cmd_payload.get("thread_id") or "").strip()
        if not target_room:
            return (
                False,
                "外部协作节点严禁越权拉取未授权 owner_self 私有文件（缺少共享讨论室授权）",
                "external_peer_private_vault_denied",
            )
        eng = get_sync_engine_fn()
        acl_ok, acl_reason = _check_shared_room_acl_for_peer(
            eng,
            from_node_id,
            target_room,
            require_write=False,
        )
        if not acl_ok:
            return (
                False,
                f"外部协作节点严禁越权拉取未授权 Vault 文件（{acl_reason}）",
                "external_peer_private_vault_denied",
            )
        return True, "", ""

    return False, f"unsupported controlled command kind: {kind}", "invalid_command_kind"


def _default_handle_discussion_invite(
    server: Any,
    from_node_id: str,
    cmd_payload: dict[str, Any],
    *,
    local_node: Any,
    peer_tier: str,
) -> dict[str, Any]:
    """Built-in handler for `discussion_invite`: enroll participant in `thread_participants` & emit SSE."""
    from . import discussion_v36, vault

    store = getattr(server, "store", None)
    if store is None:
        raise Fault(503, "本地存储未就绪，无法处理跨机讨论邀请")
    discussion_v36.setup(store)

    clean_tid = discussion_v36._safe_segment(
        str(cmd_payload.get("thread_id") or cmd_payload.get("room_id") or "").strip(),
        "thread_id",
    )
    raw_target = str(
        cmd_payload.get("target_spec")
        or cmd_payload.get("participant")
        or cmd_payload.get("target_actor")
        or cmd_payload.get("actor")
        or ""
    ).strip()
    if not raw_target:
        raise Fault(400, "discussion_invite 缺少目标成员 actor")

    local_nid = str(getattr(local_node, "node_id", "") or "").strip().lower()
    raw_node = str(
        cmd_payload.get("node_id")
        or cmd_payload.get("target_node_id")
        or cmd_payload.get("participant_node_id")
        or ""
    ).strip().lower()
    if "@" in raw_target:
        target_actor, parsed_node = discussion_v36.parse_actor_spec(raw_target, local_node_id=local_nid)
        target_node_id = "" if (raw_node == local_nid) else (raw_node or parsed_node)
    else:
        target_actor, _ = discussion_v36.parse_actor_spec(raw_target, local_node_id=local_nid)
        if raw_node and raw_node != local_nid:
            _, target_node_id = discussion_v36.parse_actor_spec(f"{target_actor}@{raw_node}", local_node_id=local_nid)
        else:
            target_node_id = ""
    if target_actor in discussion_v36.RESERVED_PARTICIPANTS:
        raise Fault(400, f"不能邀请系统保留名称：{target_actor}")

    mode = str(cmd_payload.get("context_mode") or "summary_and_vault").strip()
    if mode not in discussion_v36.VALID_CONTEXT_MODES:
        raise Fault(400, f"无效的 context_mode：{mode!r}")

    raw_title = str(cmd_payload.get("thread_title") or cmd_payload.get("title") or "跨机讨论").strip()[:240] or "跨机讨论"
    raw_note = str(cmd_payload.get("note") or "").strip()[:500]
    if peer_tier != "owner_self":
        from .sync_engine import sanitize_payload_for_external

        raw_title, _ = sanitize_payload_for_external(raw_title)
        raw_note, _ = sanitize_payload_for_external(raw_note)
    vault.check_vault_dlp(raw_title, label="thread_title", status_code=400)
    if raw_note:
        vault.check_vault_dlp(raw_note, label="note", status_code=400)

    raw_invited_by = str(
        cmd_payload.get("invited_by") or cmd_payload.get("from_actor") or cmd_payload.get("sender_actor") or "owner"
    ).strip().lower()[:80]
    invited_by = raw_invited_by if ("@" in raw_invited_by or not from_node_id) else f"{raw_invited_by}@{from_node_id}"
    default_scope = store._default_sync_scope() if hasattr(store, "_default_sync_scope") else "demo"
    scope = str(cmd_payload.get("scope") or default_scope).strip()[:128] or default_scope
    joined_at = str(cmd_payload.get("joined_at") or timestamp()).strip()[:64] or timestamp()
    raw_hops = cmd_payload.get("max_agent_hops")
    max_hops = (
        raw_hops
        if type(raw_hops) is int and discussion_v36.MIN_MAX_AGENT_HOPS <= raw_hops <= discussion_v36.MAX_MAX_AGENT_HOPS
        else discussion_v36.DEFAULT_MAX_AGENT_HOPS
    )

    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            trow = conn.execute("SELECT id FROM threads WHERE id=?", (clean_tid,)).fetchone()
            thread_created = False
            if trow is None:
                creator_actor = str(cmd_payload.get("thread_actor") or getattr(store, "owner_id", "owner") or "owner").strip()[:128]
                conn.execute(
                    "INSERT INTO threads(id, title, scope, actor, created_at, updated_at, max_agent_hops) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (clean_tid, raw_title, scope, creator_actor, joined_at, joined_at, max_hops),
                )
                thread_created = True

            # Enroll remote inviter if parseable (anti-duplication via INSERT OR IGNORE).
            inviter_base = raw_invited_by.split("@", 1)[0].strip().lower()
            if inviter_base and discussion_v36.ACTOR_RE.fullmatch(inviter_base) and inviter_base not in discussion_v36.RESERVED_PARTICIPANTS:
                inviter_node = "" if from_node_id == local_nid else from_node_id
                conn.execute(
                    "INSERT OR IGNORE INTO thread_participants("
                    "thread_id, actor, node_id, invited_by, context_mode, joined_at"
                    ") VALUES (?, ?, ?, ?, 'summary_and_vault', ?)",
                    (clean_tid, inviter_base, inviter_node, invited_by, joined_at),
                )

            existing = conn.execute(
                "SELECT * FROM thread_participants WHERE thread_id=? AND actor=? AND node_id=?",
                (clean_tid, target_actor, target_node_id),
            ).fetchone()
            already_joined = existing is not None
            if already_joined:
                if existing["context_mode"] != mode:
                    conn.execute(
                        "UPDATE thread_participants SET context_mode=? WHERE thread_id=? AND actor=? AND node_id=?",
                        (mode, clean_tid, target_actor, target_node_id),
                    )
            else:
                conn.execute(
                    "INSERT INTO thread_participants("
                    "thread_id, actor, node_id, invited_by, context_mode, joined_at"
                    ") VALUES (?, ?, ?, ?, ?, ?)",
                    (clean_tid, target_actor, target_node_id, invited_by, mode, joined_at),
                )

            # Optionally mirror additional participants list from remote invite context.
            extra_parts = cmd_payload.get("participants")
            if isinstance(extra_parts, list):
                for ep in extra_parts[:32]:
                    if not isinstance(ep, dict):
                        continue
                    ea = str(ep.get("actor") or "").strip().lower()
                    en = str(ep.get("node_id") or "").strip().lower()
                    if not ea or not discussion_v36.ACTOR_RE.fullmatch(ea) or ea in discussion_v36.RESERVED_PARTICIPANTS:
                        continue
                    if en == local_nid:
                        en = ""
                    elif not en and from_node_id and from_node_id != local_nid:
                        en = from_node_id
                    if en and not discussion_v36.NODE_ID_RE.fullmatch(en):
                        continue
                    emode = str(ep.get("context_mode") or "summary_and_vault").strip()
                    if emode not in discussion_v36.VALID_CONTEXT_MODES:
                        emode = "summary_and_vault"
                    conn.execute(
                        "INSERT OR IGNORE INTO thread_participants("
                        "thread_id, actor, node_id, invited_by, context_mode, joined_at"
                        ") VALUES (?, ?, ?, ?, ?, ?)",
                        (clean_tid, ea, en, str(ep.get("invited_by") or invited_by)[:80], emode, str(ep.get("joined_at") or joined_at)[:64]),
                    )

            part_row = conn.execute(
                "SELECT * FROM thread_participants WHERE thread_id=? AND actor=? AND node_id=?",
                (clean_tid, target_actor, target_node_id),
            ).fetchone()
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    participant = discussion_v36._format_participant_row(part_row, local_node_id=local_nid)
    bus = getattr(server, "event_bus", None) or getattr(store, "event_bus", None)
    if bus is not None and hasattr(bus, "publish"):
        try:
            bus.publish(
                "thread.participant_added",
                {
                    "thread_id": clean_tid,
                    "actor": participant["actor"],
                    "node_id": participant["node_id"],
                    "canonical_id": participant["canonical_id"],
                    "invited_by": invited_by,
                    "from_node_id": from_node_id,
                    "context_mode": mode,
                    "already_joined": already_joined,
                    "from_federation": True,
                },
            )
        except Exception:
            pass
    return {
        "ok": True,
        "thread_id": clean_tid,
        "thread_created": thread_created,
        "participant": participant,
        "already_joined": already_joined,
        "node_id": local_nid,
        "at": timestamp(),
    }


def _default_handle_discussion_message(
    server: Any,
    from_node_id: str,
    cmd_payload: dict[str, Any],
    *,
    local_node: Any,
    peer_tier: str,
) -> dict[str, Any]:
    """Built-in handler for `discussion_message`: idempotently persist message with `actor_node_id` & emit SSE."""
    from . import discussion_v36

    store = getattr(server, "store", None)
    if store is None:
        raise Fault(503, "本地存储未就绪，无法处理跨机讨论消息")

    clean_tid = discussion_v36._safe_segment(
        str(cmd_payload.get("thread_id") or cmd_payload.get("room_id") or "").strip(),
        "thread_id",
    )
    raw_msg_id = str(cmd_payload.get("message_id") or cmd_payload.get("id") or "").strip()
    message_id = discussion_v36._safe_segment(raw_msg_id, "message_id") if raw_msg_id else uid()

    local_nid = str(getattr(local_node, "node_id", "") or "").strip().lower()
    raw_actor = str(cmd_payload.get("actor") or cmd_payload.get("from_actor") or cmd_payload.get("sender_actor") or "").strip()
    if not raw_actor:
        raise Fault(400, "discussion_message 缺少发送者 actor")
    if "@" in raw_actor:
        clean_actor, parsed_node = discussion_v36.parse_actor_spec(raw_actor, local_node_id="")
    else:
        clean_actor, parsed_node = discussion_v36.parse_actor_spec(raw_actor, local_node_id="")

    raw_actor_node = str(cmd_payload.get("actor_node_id") or parsed_node or from_node_id).strip().lower()
    if peer_tier != "owner_self":
        # External peer cannot spoof another node's actor_node_id.
        eff_actor_node = from_node_id
    else:
        eff_actor_node = from_node_id if (not raw_actor_node or raw_actor_node == local_nid) else raw_actor_node
    eff_actor_node = eff_actor_node[:128]

    raw_text = cmd_payload.get("text") if "text" in cmd_payload else cmd_payload.get("body")
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise Fault(400, "discussion_message 消息正文不能为空")
    text = raw_text[:8000]
    if "\x00" in text:
        raise Fault(400, "discussion_message 包含非法空字节")

    raw_title = str(cmd_payload.get("thread_title") or cmd_payload.get("title") or "跨机讨论").strip()[:240] or "跨机讨论"
    raw_details = dict(cmd_payload.get("details")) if isinstance(cmd_payload.get("details"), dict) else {}
    if peer_tier != "owner_self":
        from .sync_engine import sanitize_payload_for_external

        text, _ = sanitize_payload_for_external(text)
        raw_title, _ = sanitize_payload_for_external(raw_title)
        raw_details, _ = sanitize_payload_for_external(raw_details)

    kind = str(cmd_payload.get("kind") or "chat").strip().lower()
    if kind not in _SAFE_DISCUSSION_MSG_KINDS:
        kind = "chat"
    raw_target = cmd_payload.get("target")
    target = str(raw_target).strip()[:128] if isinstance(raw_target, str) and raw_target.strip() else None
    turn_chain_id = str(cmd_payload.get("turn_chain_id") or "").strip()[:128]
    raw_hop = cmd_payload.get("hop_count", 0)
    hop_count = raw_hop if type(raw_hop) is int and raw_hop >= 0 else 0
    at_ts = str(cmd_payload.get("at") or cmd_payload.get("created_at") or timestamp()).strip()[:64] or timestamp()
    default_scope = store._default_sync_scope() if hasattr(store, "_default_sync_scope") else "demo"
    scope = str(cmd_payload.get("scope") or default_scope).strip()[:128] or default_scope

    raw_details["origin_node_id"] = from_node_id
    raw_details["actor_node_id"] = eff_actor_node
    raw_details["from_federation"] = True

    if not hasattr(store, "_connect"):
        # Fallback for lightweight mock stores implementing apply_synced_message.
        if hasattr(store, "apply_synced_message"):
            res = store.apply_synced_message(
                {
                    "id": message_id,
                    "message_id": message_id,
                    "thread_id": clean_tid,
                    "thread_title": raw_title,
                    "scope": scope,
                    "actor": clean_actor,
                    "actor_node_id": eff_actor_node,
                    "target": target,
                    "kind": kind,
                    "text": text,
                    "at": at_ts,
                    "details": raw_details,
                    "turn_chain_id": turn_chain_id,
                    "hop_count": hop_count,
                },
                from_node_id,
            )
            return {
                "ok": True,
                "thread_id": clean_tid,
                "message_id": message_id,
                "actor": clean_actor,
                "actor_node_id": eff_actor_node,
                "applied": bool(res.get("applied", True)),
                "duplicate": bool(res.get("duplicate", False)),
                "node_id": local_nid,
                "at": timestamp(),
            }
        raise Fault(503, "本地存储不支持写入讨论消息")

    discussion_v36.setup(store)
    applied = False
    duplicate = False
    with closing(store._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            exists = conn.execute("SELECT 1 FROM messages WHERE id=?", (message_id,)).fetchone()
            if exists is not None:
                duplicate = True
            else:
                trow = conn.execute("SELECT id FROM threads WHERE id=?", (clean_tid,)).fetchone()
                if trow is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO threads(id, title, scope, actor, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (clean_tid, raw_title, scope, clean_actor, at_ts, at_ts),
                    )
                req_parent_id = str(cmd_payload.get("parent_id") or "").strip()[:128]
                eff_parent_id = None
                if req_parent_id:
                    if conn.execute("SELECT 1 FROM messages WHERE id=?", (req_parent_id,)).fetchone() is not None:
                        eff_parent_id = req_parent_id
                    else:
                        raw_details["synced_parent_id"] = req_parent_id
                conn.execute(
                    "INSERT OR IGNORE INTO messages("
                    "id, thread_id, task_id, parent_id, actor, target, kind, text, at, details, "
                    "actor_node_id, turn_chain_id, hop_count"
                    ") VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        message_id,
                        clean_tid,
                        eff_parent_id,
                        clean_actor,
                        target,
                        kind,
                        text,
                        at_ts,
                        as_json(raw_details),
                        eff_actor_node,
                        turn_chain_id,
                        hop_count,
                    ),
                )
                conn.execute(
                    "UPDATE threads SET updated_at = CASE WHEN updated_at < ? THEN ? ELSE updated_at END WHERE id=?",
                    (at_ts, at_ts, clean_tid),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO thread_participants("
                    "thread_id, actor, node_id, invited_by, context_mode, joined_at"
                    ") VALUES (?, ?, ?, ?, 'summary_and_vault', ?)",
                    (clean_tid, clean_actor, eff_actor_node, f"{clean_actor}@{eff_actor_node}", at_ts),
                )
                applied = True
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    if applied:
        bus = getattr(server, "event_bus", None) or getattr(store, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            try:
                actors = {getattr(store, "owner_id", None), clean_actor, target}
                actors.discard(None)
                actors.discard("")
                bus.publish(
                    "message.created",
                    {
                        "thread_id": clean_tid,
                        "message_id": message_id,
                        "actor": clean_actor,
                        "actor_node_id": eff_actor_node,
                        "target": target,
                        "kind": kind,
                        "origin_node_id": from_node_id,
                        "from_federation": True,
                    },
                    actors=actors,
                )
            except Exception:
                pass

    return {
        "ok": True,
        "thread_id": clean_tid,
        "message_id": message_id,
        "actor": clean_actor,
        "actor_node_id": eff_actor_node,
        "applied": applied,
        "duplicate": duplicate,
        "node_id": local_nid,
        "at": timestamp(),
    }


def _default_handle_vault_blob_fetch(
    server: Any,
    from_node_id: str,
    cmd_payload: dict[str, Any],
    *,
    state: Path,
    local_node: Any,
    peer_tier: str,
    eff_caller_tier: str,
) -> dict[str, Any]:
    """Built-in handler for `vault_blob_fetch`: bounded <=128 KiB base64 chunks + Fail-Closed outbound DLP."""
    from . import handoff_ledger, vault

    sha256 = str(cmd_payload.get("sha256") or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(sha256):
        raise Fault(400, "vault_blob_fetch 缺少有效的 64 位十六进制 sha256")

    raw_offset = cmd_payload.get("offset", 0)
    if isinstance(raw_offset, bool) or not isinstance(raw_offset, int) or raw_offset < 0:
        raise Fault(400, "offset 须为非负整数")
    offset = int(raw_offset)

    raw_length = cmd_payload.get("length", MAX_VAULT_BLOB_CHUNK_BYTES)
    if isinstance(raw_length, bool) or not isinstance(raw_length, int) or not (1 <= raw_length <= MAX_VAULT_BLOB_CHUNK_BYTES):
        raise Fault(400, f"length 须为 1..{MAX_VAULT_BLOB_CHUNK_BYTES} 之间的整数")
    length = int(raw_length)

    store = getattr(server, "store", None)
    # Double-check external_peer blob ownership: MUST be explicitly bound to an authorized shared room!
    if peer_tier != "owner_self" or eff_caller_tier != "owner_self":
        room_id = str(cmd_payload.get("room_id") or cmd_payload.get("thread_id") or "").strip()
        if not room_id or store is None or not hasattr(store, "_connect"):
            return {
                "ok": False,
                "policy_denied": True,
                "error_code": "external_peer_private_vault_denied",
                "error": "外部协作节点严禁越权拉取未授权 owner_self 私有文件",
                "sha256": sha256,
            }
        handoff_ledger.setup(store)
        with closing(store._connect()) as conn:
            shared_row = conn.execute(
                "SELECT id FROM project_memory WHERE sha256=? AND thread_id=? AND status IN ('active', 'conflict_branch') LIMIT 1",
                (sha256, room_id),
            ).fetchone()
        if shared_row is None:
            return {
                "ok": False,
                "policy_denied": True,
                "error_code": "external_peer_private_vault_denied",
                "error": "外部协作节点严禁越权拉取未授权 owner_self 私有文件",
                "sha256": sha256,
            }

    root = vault.vault_root(state)
    blob_rel = f"blobs/sha256/{sha256[:2]}/{sha256}"
    raw_bytes: bytes | None = None
    try:
        raw_bytes = vault._safe_read_bytes(root, blob_rel, allow_no_suffix=True)
    except Fault as exc:
        if exc.status != 404:
            raise
        # Fallback: locate via project_memory.file_path if blob file was not materialized separately.
        if store is not None and hasattr(store, "_connect"):
            try:
                handoff_ledger.setup(store)
                with closing(store._connect()) as conn:
                    prow = conn.execute(
                        "SELECT file_path FROM project_memory WHERE sha256=? AND file_path<>'' LIMIT 1",
                        (sha256,),
                    ).fetchone()
                if prow is not None and prow["file_path"]:
                    raw_bytes = vault._safe_read_bytes(root, str(prow["file_path"]), allow_no_suffix=False)
            except Fault as inner_exc:
                if inner_exc.status != 404:
                    raise

    if raw_bytes is None:
        return {
            "ok": False,
            "error_code": "blob_not_found",
            "error": f"找不到指定的 Vault Blob：{sha256[:12]}",
            "sha256": sha256,
        }

    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != sha256:
        raise Fault(500, "本地 Vault Blob SHA-256 完整性校验失败，已按 Fail-Closed 拒绝出站")

    # Fail-Closed outbound DLP check over the ENTIRE blob before slicing any chunk (blocks cross-boundary leaks!).
    try:
        full_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "ok": False,
            "policy_denied": True,
            "dlp_blocked": True,
            "error_code": "dlp_blocked",
            "error": "Vault Blob 包含无法按 UTF-8 校验的内容，已按出站 DLP Fail-Closed 拦截",
            "sha256": sha256,
        }
    clean_dlp, dlp_reason = vault.scan_vault_dlp(full_text)
    if not clean_dlp:
        return {
            "ok": False,
            "policy_denied": True,
            "dlp_blocked": True,
            "error_code": "dlp_blocked",
            "error": f"出站 DLP 安全拦截：{dlp_reason}",
            "sha256": sha256,
        }

    total_bytes = len(raw_bytes)
    if offset > total_bytes:
        raise Fault(400, f"offset ({offset}) 超出文件总长度 ({total_bytes})")
    chunk = raw_bytes[offset : offset + length]
    next_offset = offset + len(chunk)
    eof = next_offset >= total_bytes
    chunk_b64 = base64.b64encode(chunk).decode("ascii")
    return {
        "ok": True,
        "sha256": sha256,
        "offset": offset,
        "length": len(chunk),
        "total_bytes": total_bytes,
        "next_offset": next_offset,
        "eof": eof,
        "chunk_b64": chunk_b64,
        "chunk_sha256": hashlib.sha256(chunk).hexdigest(),
        "node_id": str(getattr(local_node, "node_id", "") or ""),
        "at": timestamp(),
    }


# ---------------------------------------------------------------------------
# Unified Inbound E2EE Envelope Processor (Shared by Direct & Blind Relay)
# ---------------------------------------------------------------------------

def handle_incoming_envelope(
    server: Any,
    from_node_id: str,
    plaintext: bytes,
    raw_envelope: dict[str, Any],
    *,
    source_transport: str = "e2ee_relay",
    peer_ip: str = "",
    allow_inline_reply: bool = False,
) -> dict[str, Any] | None:
    """Process a decrypted E2EE envelope (`heartbeat`, `heartbeat_ack`, `node_command`, `node_reply`)."""
    from . import node_federation

    try:
        msg = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(msg, dict):
        return None

    state = Path(server.state)
    fed_store: node_federation.NodeFederationStore = server.node_federation
    local_node = node_federation.build_local_hub_identity(server)
    msg_type = str(msg.get("type") or "").strip().lower()
    now_epoch = time.time()

    existing_peer = fed_store.get_node(from_node_id)

    def _build_signed_rejection(
        envelope_id: str,
        *,
        kind: str,
        error_msg: str,
        trust_tier: str,
    ) -> dict[str, Any]:
        reply_payload: dict[str, Any] = {
            "error": error_msg,
            "policy_denied": True,
            "trust_tier": trust_tier,
            "kind": kind,
            "node_id": local_node.node_id,
            "at": timestamp(),
        }
        sig_info = node_federation.sign_node_reply(
            state,
            envelope_id,
            local_node.node_id,
            "rejected",
            reply_payload,
        )
        return {
            "type": "node_reply",
            "envelope_id": envelope_id,
            "node_id": local_node.node_id,
            "status": "rejected",
            "error": error_msg,
            "policy_denied": True,
            "reply": reply_payload,
            "device_public_key": sig_info["public_key"],
            "device_signature": sig_info["signature"],
            "at": timestamp(),
        }

    # Strict trust-table gate: reject unknown or revoked nodes immediately before any execution!
    if existing_peer is None or bool(existing_peer.revoked_at):
        reason_code = "node_revoked" if existing_peer is not None else "node_not_trusted"
        peer_tier = existing_peer.trust_tier if existing_peer is not None else "untrusted"
        env_id = str(msg.get("envelope_id") or "").strip()
        cmd_kind = str(msg.get("kind") or "").strip().lower()
        try:
            fed_store.record_policy_audit(
                node_id=from_node_id,
                envelope_id=env_id,
                msg_type=msg_type,
                kind=cmd_kind,
                trust_tier=peer_tier,
                decision="rejected",
                reason=reason_code,
                source_transport=source_transport,
                peer_ip=peer_ip,
            )
        except Exception:
            pass
        if hasattr(server, "event_bus"):
            server.event_bus.publish(
                "nodes.updated",
                {
                    "action": "policy_denied",
                    "node_id": from_node_id,
                    "envelope_id": env_id,
                    "msg_type": msg_type,
                    "kind": cmd_kind,
                    "reason": reason_code,
                    "policy_denied": True,
                },
                owner_only=True,
            )
        if msg_type == "node_command" and env_id and allow_inline_reply:
            err_text = "节点已吊销或不在本地信任列表中，拒绝执行指令"
            return _build_signed_rejection(
                env_id,
                kind=cmd_kind or "saber_command",
                error_msg=err_text,
                trust_tier=peer_tier,
            )
        return None

    allow_lb = bool(getattr(server, "allow_loopback_peers", False))

    def _touch_peer(*, extra_meta: dict[str, Any] | None = None) -> None:
        meta = extra_meta or {}
        raw_eps = meta.get("candidate_endpoints") if isinstance(meta.get("candidate_endpoints"), list) else None
        clean_eps = (
            _sanitize_endpoints_list(raw_eps, allow_loopback=allow_lb, max_items=MAX_CANDIDATE_ENDPOINTS)
            if raw_eps is not None
            else None
        )
        if existing_peer is not None:
            raw_card = meta.get("agent_card") if isinstance(meta.get("agent_card"), dict) else None
            fed_store.upsert_node(
                node_id=existing_peer.node_id,
                form_id=str(meta.get("form_id") or existing_peer.form_id),
                display_name=str(meta.get("display_name") or existing_peer.display_name),
                role="spoke",
                hostname=str(meta.get("hostname") or existing_peer.hostname),
                os_family=str(meta.get("os_family") or existing_peer.os_family),
                local_agents=meta.get("local_agents") if isinstance(meta.get("local_agents"), list) else existing_peer.local_agents,
                paired_actor=existing_peer.paired_actor,
                peer_ed25519_pub=existing_peer.peer_ed25519_pub,
                peer_x25519_pub=existing_peer.peer_x25519_pub,
                sas_fingerprint=existing_peer.sas_fingerprint,
                candidate_endpoints=clean_eps if clean_eps else existing_peer.candidate_endpoints,
                rendezvous_url=existing_peer.rendezvous_url,
                active_transport=source_transport or existing_peer.active_transport,
                last_probe_at=timestamp(now_epoch),
                role_title=str(meta.get("role_title") or existing_peer.role_title),
                visual_preset=str(meta.get("visual_preset") or existing_peer.visual_preset),
                persona_meta=meta.get("persona_meta") if isinstance(meta.get("persona_meta"), dict) else existing_peer.persona_meta,
                agent_card=raw_card,
                now=now_epoch,
            )

    def _get_or_init_sync_engine():
        getter = getattr(server, "get_sync_engine", None)
        if callable(getter):
            try:
                eng = getter()
                if eng is not None:
                    return eng
            except Exception:
                pass
        eng = getattr(server, "sync_engine", None)
        if eng is not None:
            return eng
        try:
            from .sync_engine import SyncEngine

            eng = SyncEngine(
                state,
                federation_store=fed_store,
                peer_transport=getattr(server, "node_transport", None),
                local_node_id=local_node.node_id,
                event_bus=getattr(server, "event_bus", None),
                store=getattr(server, "store", None),
            )
            server.sync_engine = eng
            return eng
        except Exception:
            return None

    if msg_type == "heartbeat":
        if not node_federation.is_kind_allowed_for_node(existing_peer, "heartbeat"):
            try:
                fed_store.record_policy_audit(
                    node_id=from_node_id,
                    msg_type="heartbeat",
                    kind="heartbeat",
                    trust_tier=existing_peer.trust_tier,
                    decision="rejected",
                    reason="heartbeat_not_allowed",
                    source_transport=source_transport,
                    peer_ip=peer_ip,
                )
            except Exception:
                pass
            return None
        _touch_peer(extra_meta=msg)
        sync_digests = msg.get("sync_digests")
        if isinstance(sync_digests, dict) and sync_digests:
            eng = _get_or_init_sync_engine()
            if eng is not None and hasattr(eng, "note_remote_digests"):
                try:
                    eng.note_remote_digests(
                        from_node_id,
                        sync_digests,
                        trust_tier=existing_peer.trust_tier,
                    )
                except Exception:
                    pass
        if hasattr(server, "event_bus"):
            server.event_bus.publish(
                "nodes.updated",
                {"action": "heartbeat", "node_id": from_node_id, "active_transport": source_transport},
                owner_only=True,
            )
        if allow_inline_reply:
            ack_payload: dict[str, Any] = {
                "type": "heartbeat_ack",
                "node_id": local_node.node_id,
                "display_name": local_node.display_name,
                "form_id": local_node.form_id,
                "os_family": local_node.os_family,
                "at": timestamp(now_epoch),
            }
            if isinstance(local_node.agent_card, dict) and local_node.agent_card:
                ack_payload["agent_card"] = local_node.agent_card
            eng = _get_or_init_sync_engine()
            if eng is not None and hasattr(eng, "build_sync_digests_for_peer"):
                try:
                    digests = eng.build_sync_digests_for_peer(from_node_id, existing_peer.trust_tier)
                    if digests:
                        ack_payload["sync_proto"] = 1
                        ack_payload["sync_digests"] = digests
                except Exception:
                    pass
            return ack_payload
        return None

    if msg_type == "heartbeat_ack":
        if not node_federation.is_kind_allowed_for_node(existing_peer, "heartbeat"):
            try:
                fed_store.record_policy_audit(
                    node_id=from_node_id,
                    msg_type="heartbeat_ack",
                    kind="heartbeat",
                    trust_tier=existing_peer.trust_tier,
                    decision="rejected",
                    reason="heartbeat_not_allowed",
                    source_transport=source_transport,
                    peer_ip=peer_ip,
                )
            except Exception:
                pass
            return None
        _touch_peer(extra_meta=msg)
        sync_digests = msg.get("sync_digests")
        if isinstance(sync_digests, dict) and sync_digests:
            eng = _get_or_init_sync_engine()
            if eng is not None and hasattr(eng, "note_remote_digests"):
                try:
                    eng.note_remote_digests(
                        from_node_id,
                        sync_digests,
                        trust_tier=existing_peer.trust_tier,
                    )
                except Exception:
                    pass
        return None

    if msg_type in SYNC_ENVELOPE_TYPES:
        _touch_peer()
        eng = _get_or_init_sync_engine()
        if eng is None:
            return None
        peer_tier = existing_peer.trust_tier or node_federation.DEFAULT_TRUST_TIER
        sync_result = eng.handle_inbound_envelope(
            msg,
            peer_node_id=from_node_id,
            trust_tier=peer_tier,
        )
        if not isinstance(sync_result, dict):
            return None
        if sync_result.get("policy_denied"):
            try:
                fed_store.record_policy_audit(
                    node_id=from_node_id,
                    envelope_id=str(msg.get("batch_id") or msg.get("req_id") or ""),
                    msg_type=msg_type,
                    kind=str(sync_result.get("required_kind") or "sync"),
                    trust_tier=peer_tier,
                    decision="rejected",
                    reason=str(sync_result.get("error_code") or sync_result.get("error") or "sync_policy_denied"),
                    source_transport=source_transport,
                    peer_ip=peer_ip,
                )
            except Exception:
                pass
            if hasattr(server, "event_bus"):
                server.event_bus.publish(
                    "nodes.updated",
                    {
                        "action": "policy_denied",
                        "node_id": from_node_id,
                        "msg_type": msg_type,
                        "trust_tier": peer_tier,
                        "reason": str(sync_result.get("error_code") or "sync_policy_denied"),
                        "policy_denied": True,
                    },
                    owner_only=True,
                )
        reply_env = sync_result.get("reply_envelope")
        if isinstance(reply_env, dict):
            if allow_inline_reply:
                return reply_env

            def _bg_send_sync_reply(target_id: str, payload_obj: dict[str, Any]) -> None:
                transport: NodeTransport | None = getattr(server, "node_transport", None)
                if transport is None:
                    transport = NodeTransport(server)
                    server.node_transport = transport
                try:
                    transport.send_envelope(target_id, payload_obj)
                except Exception:
                    pass

            threading.Thread(
                target=_bg_send_sync_reply,
                args=(from_node_id, reply_env),
                name=f"e2ee-sync-{from_node_id[:12]}",
                daemon=True,
            ).start()
        return None

    if msg_type == "node_command":
        _touch_peer()
        envelope_id = str(msg.get("envelope_id") or "").strip()
        if not envelope_id:
            return None
        kind = str(msg.get("kind") or "saber_command").strip().lower()
        cmd_payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}

        def _reject_command(err_text: str, audit_reason: str) -> dict[str, Any] | None:
            peer_tier = existing_peer.trust_tier or node_federation.DEFAULT_TRUST_TIER
            try:
                fed_store.record_policy_audit(
                    node_id=from_node_id,
                    envelope_id=envelope_id,
                    msg_type="node_command",
                    kind=kind,
                    trust_tier=peer_tier,
                    decision="rejected",
                    reason=audit_reason,
                    source_transport=source_transport,
                    peer_ip=peer_ip,
                )
            except Exception:
                pass
            if hasattr(server, "event_bus"):
                server.event_bus.publish(
                    "nodes.updated",
                    {
                        "action": "policy_denied",
                        "node_id": from_node_id,
                        "envelope_id": envelope_id,
                        "kind": kind,
                        "trust_tier": peer_tier,
                        "reason": audit_reason,
                        "policy_denied": True,
                    },
                    owner_only=True,
                )
            rej_reply = _build_signed_rejection(
                envelope_id,
                kind=kind,
                error_msg=err_text,
                trust_tier=peer_tier,
            )
            if allow_inline_reply:
                return rej_reply

            def _bg_send_rejection() -> None:
                transport: NodeTransport | None = getattr(server, "node_transport", None)
                if transport is None:
                    transport = NodeTransport(server)
                    server.node_transport = transport
                try:
                    transport.send_envelope(from_node_id, rej_reply)
                except Exception:
                    pass

            threading.Thread(
                target=_bg_send_rejection,
                name=f"e2ee-rej-{envelope_id[:8]}",
                daemon=True,
            ).start()
            return None

        # SEC-P0-01: Strictly allow ONLY command kinds in COMMAND_KINDS (blocks heartbeat/roundtable/unknown bypass!).
        if kind not in COMMAND_KINDS:
            return _reject_command(
                f"拒绝非命令类型 {kind!r} 通过 node_command 通道执行",
                "invalid_command_kind",
            )

        # Strict trust-tier policy gate BEFORE any local Saber / command execution!
        peer_tier = existing_peer.trust_tier or node_federation.DEFAULT_TRUST_TIER

        # NEW-P0-04: Extract & normalize hop_count / visited_nodes / caller_tier BEFORE command execution!
        raw_params = cmd_payload.get("params") if isinstance(cmd_payload.get("params"), dict) else {}
        raw_meta = raw_params.get("metadata") if isinstance(raw_params.get("metadata"), dict) else {}
        hop_source: dict[str, Any] = {}
        for key in ("hop_count", "visited_nodes", "caller_tier", "caller_node_id"):
            if msg.get(key) is not None:
                hop_source[key] = msg.get(key)
            elif cmd_payload.get(key) is not None:
                hop_source[key] = cmd_payload.get(key)
            elif raw_meta.get(key) is not None:
                hop_source[key] = raw_meta.get(key)
        hop_info = node_federation.normalize_federation_hop_metadata(
            hop_source,
            from_node_id=from_node_id,
            peer_trust_tier=peer_tier,
        )
        eff_hop_count = max(1, int(hop_info["hop_count"]))
        eff_visited = list(hop_info["visited_nodes"])
        eff_caller_tier = str(hop_info["caller_tier"] or peer_tier)
        eff_caller_node_id = str(hop_info["caller_node_id"] or from_node_id)

        if kind in CONTROLLED_DISCUSSION_VAULT_KINDS:
            ctrl_ok, ctrl_err, ctrl_reason = _authorize_controlled_command_policy(
                server,
                existing_peer,
                kind,
                cmd_payload,
                from_node_id=from_node_id,
                eff_caller_tier=eff_caller_tier,
                get_sync_engine_fn=_get_or_init_sync_engine,
            )
            if not ctrl_ok:
                return _reject_command(ctrl_err, ctrl_reason)
        elif not node_federation.is_kind_allowed_for_node(existing_peer, kind):
            if kind in {"saber_command", "a2a_jsonrpc"}:
                err_text = f"外部协作节点未获授权执行本机 Saber 指令（当前信任级别：{peer_tier}）"
            else:
                err_text = f"外部协作节点未获授权执行 {kind} 指令（当前信任级别：{peer_tier}）"
            return _reject_command(err_text, err_text)

        # Fail-closed hard ceiling + cycle/hop-limit defense BEFORE local Saber / A2A execution.
        if kind in {"saber_command", "a2a_jsonrpc"}:
            if peer_tier != node_federation.TRUST_TIER_OWNER_SELF or eff_caller_tier != node_federation.TRUST_TIER_OWNER_SELF:
                err_text = f"外部协作节点未获授权执行本机 Saber 指令（当前信任级别：{eff_caller_tier}）"
                return _reject_command(err_text, "external_peer_saber_ceiling")
            if local_node.node_id.strip().lower() in eff_visited:
                return _reject_command(
                    f"检测到跨节点环路调用（visited={','.join(eff_visited)}），已拦截",
                    "federation_cycle_detected",
                )
            if eff_hop_count > node_federation.MAX_FEDERATION_HOPS:
                return _reject_command(
                    f"跨节点委派跳数超限（hop_count={eff_hop_count} > {node_federation.MAX_FEDERATION_HOPS}），已拒绝",
                    "hop_limit_exceeded",
                )
            revoked_fn = getattr(server, "is_saber_revoked", None)
            if callable(revoked_fn) and revoked_fn():
                return _reject_command("本机 Saber 处于已撤权状态，拒绝执行远端指令", "saber_revoked")

        forwarded_visited = list(eff_visited)
        local_id_norm = local_node.node_id.strip().lower()
        if local_id_norm and local_id_norm not in forwarded_visited:
            forwarded_visited.append(local_id_norm)

        def _prepare_forwarded_payload() -> dict[str, Any]:
            fwd = dict(cmd_payload)
            fwd["hop_count"] = eff_hop_count
            fwd["visited_nodes"] = list(forwarded_visited)
            fwd["caller_tier"] = eff_caller_tier
            fwd["caller_node_id"] = eff_caller_node_id
            if kind == "a2a_jsonrpc":
                params_copy = dict(fwd.get("params")) if isinstance(fwd.get("params"), dict) else {}
                meta_copy = dict(params_copy.get("metadata")) if isinstance(params_copy.get("metadata"), dict) else {}
                meta_copy["hop_count"] = eff_hop_count
                meta_copy["visited_nodes"] = list(forwarded_visited)
                meta_copy["caller_tier"] = eff_caller_tier
                meta_copy["caller_node_id"] = eff_caller_node_id
                params_copy["metadata"] = meta_copy
                fwd["params"] = params_copy
            return fwd

        def _execute_and_build_reply() -> dict[str, Any]:
            if kind == "ping":
                status = "replied"
                reply_payload: dict[str, Any] = {
                    "pong": True,
                    "node_id": local_node.node_id,
                    "form_id": local_node.form_id,
                    "display_name": local_node.display_name,
                    "echo": str(cmd_payload.get("prompt") or "ping")[:240],
                    "transport": source_transport,
                    "at": timestamp(),
                }
            elif kind in {"saber_command", "a2a_jsonrpc"}:
                forwarded_payload = _prepare_forwarded_payload()
                caller = getattr(server, "local_saber_command_handler", None)
                if callable(caller):
                    try:
                        res = caller(forwarded_payload)
                        status = "replied"
                        reply_payload = res if isinstance(res, dict) else {"reply": str(res)}
                    except Exception as exc:
                        status = "failed"
                        reply_payload = {"error": f"{type(exc).__name__}: {exc}"}
                else:
                    try:
                        saber_port = getattr(server, "saber_port", None) or int(
                            os.environ.get("AVALON_SABER_PORT", str(DEFAULT_SABER_PORT)) or DEFAULT_SABER_PORT
                        )
                        target_path = "/" if kind == "a2a_jsonrpc" else "/command"
                        res = _call_local_saber_http(
                            state,
                            saber_port,
                            target_path,
                            forwarded_payload,
                            timeout=60.0,
                            caller_tier=eff_caller_tier,
                            hop_count=eff_hop_count,
                            visited_nodes=forwarded_visited,
                            caller_node_id=eff_caller_node_id,
                        )
                        status = "replied"
                        reply_payload = res if isinstance(res, dict) else {"reply": str(res)}
                    except Exception as exc:
                        status = "failed"
                        reply_payload = {"error": f"对端 Saber 执行不可用：{type(exc).__name__}"}
            elif kind in CONTROLLED_DISCUSSION_VAULT_KINDS:
                custom_handler = _resolve_custom_command_handler(server, kind)
                ctx = {
                    "server": server,
                    "from_node_id": from_node_id,
                    "peer_node": existing_peer,
                    "trust_tier": peer_tier,
                    "caller_tier": eff_caller_tier,
                    "source_transport": source_transport,
                    "envelope_id": envelope_id,
                    "kind": kind,
                    "local_node": local_node,
                }
                try:
                    if custom_handler is not None:
                        res = _invoke_custom_command_handler(custom_handler, cmd_payload, ctx)
                    elif kind == "discussion_invite":
                        res = _default_handle_discussion_invite(
                            server,
                            from_node_id,
                            cmd_payload,
                            local_node=local_node,
                            peer_tier=eff_caller_tier,
                        )
                    elif kind == "discussion_message":
                        res = _default_handle_discussion_message(
                            server,
                            from_node_id,
                            cmd_payload,
                            local_node=local_node,
                            peer_tier=eff_caller_tier,
                        )
                    else:
                        res = _default_handle_vault_blob_fetch(
                            server,
                            from_node_id,
                            cmd_payload,
                            state=state,
                            local_node=local_node,
                            peer_tier=peer_tier,
                            eff_caller_tier=eff_caller_tier,
                        )
                    if isinstance(res, dict) and res.get("policy_denied"):
                        status = "rejected"
                        reply_payload = dict(res)
                        reply_payload.setdefault("kind", kind)
                        reply_payload.setdefault("trust_tier", peer_tier)
                        audit_reason = str(
                            res.get("error_code")
                            or ("vault_blob_dlp_blocked" if res.get("dlp_blocked") else f"{kind}_policy_denied")
                        )
                        try:
                            fed_store.record_policy_audit(
                                node_id=from_node_id,
                                envelope_id=envelope_id,
                                msg_type="node_command",
                                kind=kind,
                                trust_tier=peer_tier,
                                decision="rejected",
                                reason=audit_reason,
                                source_transport=source_transport,
                                peer_ip=peer_ip,
                            )
                        except Exception:
                            pass
                    elif isinstance(res, dict) and res.get("ok") is False:
                        status = "failed"
                        reply_payload = dict(res)
                    else:
                        status = "replied"
                        reply_payload = res if isinstance(res, dict) else {"ok": True, "result": res}
                except Fault as exc:
                    if exc.status == 403:
                        status = "rejected"
                        reply_payload = {
                            "ok": False,
                            "policy_denied": True,
                            "error": str(exc.message),
                            "kind": kind,
                            "trust_tier": peer_tier,
                        }
                        try:
                            fed_store.record_policy_audit(
                                node_id=from_node_id,
                                envelope_id=envelope_id,
                                msg_type="node_command",
                                kind=kind,
                                trust_tier=peer_tier,
                                decision="rejected",
                                reason=str(exc.message)[:160],
                                source_transport=source_transport,
                                peer_ip=peer_ip,
                            )
                        except Exception:
                            pass
                    else:
                        status = "failed"
                        reply_payload = {"ok": False, "status_code": exc.status, "error": str(exc.message)}
                except Exception as exc:
                    status = "failed"
                    reply_payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            else:
                # Defensive fail-closed branch: never fall through to Saber execution.
                status = "rejected"
                reply_payload = {
                    "error": f"unsupported node_command kind: {kind}",
                    "policy_denied": True,
                }

            sig_info = node_federation.sign_node_reply(
                state,
                envelope_id,
                local_node.node_id,
                status,
                reply_payload,
            )
            return {
                "type": "node_reply",
                "envelope_id": envelope_id,
                "node_id": local_node.node_id,
                "status": status,
                "reply": reply_payload,
                "device_public_key": sig_info["public_key"],
                "device_signature": sig_info["signature"],
                "at": timestamp(),
            }

        if allow_inline_reply:
            return _execute_and_build_reply()

        # Async execution for blind-relay deliveries so poll loop stays responsive.
        def _bg_exec_and_send() -> None:
            reply_msg = _execute_and_build_reply()
            transport: NodeTransport | None = getattr(server, "node_transport", None)
            if transport is None:
                transport = NodeTransport(server)
                server.node_transport = transport
            try:
                transport.send_envelope(from_node_id, reply_msg)
            except Exception:
                pass

        threading.Thread(
            target=_bg_exec_and_send,
            name=f"e2ee-cmd-{envelope_id[:8]}",
            daemon=True,
        ).start()
        return None

    if msg_type == "node_reply":
        _touch_peer()
        envelope_id = str(msg.get("envelope_id") or "").strip()
        if not envelope_id:
            return None
        reply_status = str(msg.get("status") or "replied").strip()
        reply_payload = msg.get("reply")
        if not isinstance(reply_payload, dict):
            reply_payload = {"text": str(reply_payload or "")}
        dev_pub = msg.get("device_public_key")
        dev_sig = msg.get("device_signature")
        if existing_peer is not None and existing_peer.peer_ed25519_pub:
            if not dev_pub or not dev_sig:
                return None
            if str(dev_pub).strip().lower() != existing_peer.peer_ed25519_pub.strip().lower():
                return None
        try:
            fed_store.record_reply(
                envelope_id=envelope_id,
                node_id=from_node_id,
                paired_actor=existing_peer.paired_actor if existing_peer else "",
                status=reply_status,
                reply_payload=reply_payload,
                device_public_key=str(dev_pub) if dev_pub else None,
                device_signature=str(dev_sig) if dev_sig else None,
                require_signature=bool(existing_peer and existing_peer.peer_ed25519_pub),
            )
            if hasattr(server, "event_bus"):
                server.event_bus.publish(
                    "nodes.updated",
                    {
                        "action": "node_reply",
                        "node_id": from_node_id,
                        "envelope_id": envelope_id,
                        "status": reply_status,
                        "active_transport": source_transport,
                    },
                    owner_only=True,
                )
        except Fault:
            pass
        return None

    return None


# ---------------------------------------------------------------------------
# Unified 3-Tier E2EE Data Plane + 25s Heartbeat Loop (`NodeTransport`)
# ---------------------------------------------------------------------------

class NodeTransport:
    """Unified 3-tier E2EE transport: Tailscale direct (Tier 1) -> LAN direct (Tier 2) -> E2EE blind relay (explicit opt-in Tier 3)."""

    def __init__(
        self,
        server: Any,
        *,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_SECONDS,
        lan_timeout: float = LAN_DIRECT_TIMEOUT,
        tailscale_timeout: float = TAILSCALE_DIRECT_TIMEOUT,
        lan_fast_connect_timeout: float = LAN_FAST_CONNECT_TIMEOUT,
    ) -> None:
        self.server = server
        self.heartbeat_interval = max(1.0, float(heartbeat_interval))
        self.lan_timeout = max(0.1, float(lan_timeout))
        self.tailscale_timeout = max(0.1, float(tailscale_timeout))
        self.lan_fast_connect_timeout = max(0.1, float(lan_fast_connect_timeout))
        self.health_tracker = EndpointHealthTracker()
        self._last_good_lock = threading.Lock()
        self._last_good_urls: dict[str, str] = {}
        self._command_handlers_lock = threading.Lock()
        self._command_handlers: dict[str, Callable[..., Any]] = {}
        self._last_iface_signature: tuple[str, ...] = ()
        self._last_upgrade_probe_at: dict[str, float] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def register_command_handler(self, kind: str, handler: Callable[..., Any]) -> None:
        """Register a local handler callback for a controlled cross-node command kind."""
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in COMMAND_KINDS:
            raise Fault(400, f"不支持注册非受控跨机指令处理器：{kind!r}")
        if not callable(handler):
            raise Fault(400, "指令处理器必须为可调用对象")
        with self._command_handlers_lock:
            self._command_handlers[clean_kind] = handler

    def unregister_command_handler(self, kind: str) -> None:
        clean_kind = str(kind or "").strip().lower()
        with self._command_handlers_lock:
            self._command_handlers.pop(clean_kind, None)

    def get_command_handler(self, kind: str) -> Callable[..., Any] | None:
        clean_kind = str(kind or "").strip().lower()
        with self._command_handlers_lock:
            return self._command_handlers.get(clean_kind)

    def _get_last_good_url(self, state: Path, target_node_id: str) -> str:
        key = str(target_node_id or "").strip().lower()
        with self._last_good_lock:
            cached = self._last_good_urls.get(key, "")
        if cached:
            return cached
        persisted = get_last_good_endpoint(state, key)
        if persisted:
            with self._last_good_lock:
                self._last_good_urls[key] = persisted
        return persisted

    def _remember_last_good_url(self, state: Path, target_node_id: str, endpoint_url: str) -> None:
        key = str(target_node_id or "").strip().lower()
        clean_url = str(endpoint_url or "").strip().rstrip("/")
        if not key or not clean_url:
            return
        with self._last_good_lock:
            self._last_good_urls[key] = clean_url
        try:
            record_last_good_endpoint(state, key, clean_url)
        except OSError:
            pass

    def forget_peer(self, target_node_id: str) -> None:
        key = str(target_node_id or "").strip().lower()
        if not key:
            return
        with self._last_good_lock:
            self._last_good_urls.pop(key, None)
        self._last_upgrade_probe_at.pop(key, None)
        self.health_tracker.forget_peer(key)

    def get_peer_health(self, target_node_id: str, *, active_transport: str = "", last_seen: float | None = None) -> dict[str, Any]:
        return self.health_tracker.get_peer_health(
            target_node_id,
            active_transport=active_transport,
            last_seen=last_seen,
        )

    def probe_direct_upgrade_for_peer(
        self,
        target_node_id: str,
        *,
        probe_fn: Callable[[str, float], Any] | None = None,
        allow_loopback: bool | None = None,
    ) -> dict[str, Any]:
        """Hysteresis direct-path upgrade probe for a peer currently falling back to blind relay."""
        from . import node_federation

        state = Path(self.server.state)
        fed_store: node_federation.NodeFederationStore = self.server.node_federation
        target = fed_store.get_node(target_node_id)
        if target is None or target.revoked_at:
            return {"upgraded": False, "reason": "node_unavailable"}
        eff_allow_lb = self._allow_loopback() if allow_loopback is None else bool(allow_loopback)
        direct_eps = sort_peer_endpoints(
            [ep for ep in (target.candidate_endpoints or []) if isinstance(ep, dict)],
            last_good_url=self._get_last_good_url(state, target_node_id),
            local_lan_ips=self._local_lan_ips(),
            allow_loopback=eff_allow_lb,
        )
        if not direct_eps:
            return {"upgraded": False, "reason": "no_direct_endpoints"}
        winner = happy_eyeballs_precheck(
            direct_eps,
            probe_fn=probe_fn,
            timeout=self.lan_timeout,
            allow_loopback=eff_allow_lb,
            ca_file=getattr(self.server, "rendezvous_ca_file", None),
            health_tracker=self.health_tracker,
            peer_node_id=target_node_id,
        )
        if winner is None:
            self.health_tracker.reset_direct_upgrade_streak(target_node_id)
            return {"upgraded": False, "streak": 0, "reason": "direct_unreachable"}
        route_kind = str(winner.get("route_kind") or node_federation.TRANSPORT_LAN_DIRECT)
        hyst = self.health_tracker.record_direct_upgrade_probe(
            target_node_id,
            winner["url"],
            ok=True,
            route_kind=route_kind,
            rtt_ms=winner.get("rtt_ms"),
        )
        if hyst["should_upgrade"]:
            self._remember_last_good_url(state, target_node_id, winner["url"])
            fed_store.update_node_transport(target_node_id, route_kind, last_probe_at=timestamp())
            self.health_tracker.reset_direct_upgrade_streak(target_node_id)
            return {
                "upgraded": True,
                "active_transport": route_kind,
                "endpoint": winner["url"],
                "rtt_ms": winner.get("rtt_ms"),
                "streak": hyst["streak"],
            }
        return {
            "upgraded": False,
            "pending_hysteresis": True,
            "endpoint": winner["url"],
            "route_kind": route_kind,
            "rtt_ms": winner.get("rtt_ms"),
            "streak": hyst["streak"],
            "required_streak": hyst["required_streak"],
        }

    def _allow_loopback(self) -> bool:
        if getattr(self.server, "allow_loopback_peers", False):
            return True
        override = getattr(self.server, "candidate_endpoints_override", None)
        if isinstance(override, list) and any(
            isinstance(ep, dict) and _is_loopback_host(str(ep.get("host") or ""))
            for ep in override
        ):
            return True
        return False

    def _local_lan_ips(self) -> list[str]:
        override = getattr(self.server, "local_lan_ips_override", None)
        if isinstance(override, (list, tuple, set)):
            return [str(x) for x in override if x]
        from . import node_federation

        return [
            item["ip"]
            for item in node_federation.enumerate_local_ipv4_addresses()
            if item.get("kind") == "lan" and item.get("ip")
        ]

    def _local_candidate_endpoints(self) -> list[dict[str, Any]]:
        override = getattr(self.server, "candidate_endpoints_override", None)
        if isinstance(override, list):
            return list(override)
        from . import node_federation

        peer_srv = getattr(self.server, "peer_server", None)
        peer_port = peer_srv.server_port if peer_srv is not None else node_federation.default_peer_port()
        eps = node_federation.enumerate_candidate_endpoints(port=peer_port, scheme="http")
        if self._allow_loopback() and peer_srv is not None and peer_srv.server_port > 0:
            if not any(ep.get("host") == "127.0.0.1" for ep in eps):
                eps.append(
                    {
                        "kind": "lan",
                        "host": "127.0.0.1",
                        "port": peer_srv.server_port,
                        "url": f"http://127.0.0.1:{peer_srv.server_port}",
                    }
                )
        return eps

    def send_envelope(
        self,
        target_node_id: str,
        inner_payload: dict[str, Any],
        *,
        allow_loopback: bool | None = None,
        skip_direct: bool = False,
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
        skip_if_tx_busy: bool = False,
    ) -> dict[str, Any]:
        """Encrypt lazily per-delivery and route over Tier 1 LAN -> Tier 2 Tailscale -> Tier 3 E2EE Blind Relay."""
        from . import edge_client, node_federation

        state = Path(self.server.state)
        fed_store: node_federation.NodeFederationStore = self.server.node_federation
        local_node = node_federation.build_local_hub_identity(self.server)
        target = fed_store.get_node(target_node_id)
        if target is None:
            raise Fault(404, f"找不到目标联邦节点：{target_node_id}")
        if target.revoked_at:
            raise Fault(403, f"目标联邦节点 {target_node_id} 已被吊销")
        sess_preview = e2ee.load_e2ee_session(state, target_node_id)
        if sess_preview is None:
            raise Fault(404, f"找不到与节点 {target_node_id} 的 E2EE 会话密钥")

        ed_priv = e2ee.load_or_create_identity_key(state, create=True)
        tx_lock = _tx_lock_for(state, target_node_id)
        eff_allow_loopback = self._allow_loopback() if allow_loopback is None else bool(allow_loopback)
        ca_file = getattr(self.server, "rendezvous_ca_file", None)

        msg_type = str(inner_payload.get("type") or "").strip().lower()
        cmd_kind = str(inner_payload.get("kind") or "").strip().lower()
        is_slow_command = msg_type == "node_command" and cmd_kind not in {"", "ping"}
        if read_timeout is not None:
            eff_read_timeout = max(0.2, min(float(read_timeout), MAX_COMMAND_READ_TIMEOUT))
        elif is_slow_command:
            eff_read_timeout = DEFAULT_COMMAND_READ_TIMEOUT
        else:
            eff_read_timeout = max(PING_READ_TIMEOUT, self.lan_timeout)

        lan_eps: list[dict[str, Any]] = []
        ts_eps: list[dict[str, Any]] = []
        for ep in target.candidate_endpoints or []:
            if not isinstance(ep, dict):
                continue
            kind = _classify_endpoint_kind(ep, allow_loopback=eff_allow_loopback)
            if kind is None:
                continue
            if kind == "tailscale":
                ts_eps.append(ep)
            elif kind == "lan":
                lan_eps.append(ep)

        last_good_url = self._get_last_good_url(state, target_node_id)
        if ts_eps:
            ts_eps = sort_peer_endpoints(
                ts_eps,
                last_good_url=last_good_url,
                allow_loopback=eff_allow_loopback,
                prefer_tailscale=True,
            )
        if lan_eps:
            lan_eps = sort_peer_endpoints(
                lan_eps,
                last_good_url=last_good_url,
                local_lan_ips=self._local_lan_ips(),
                allow_loopback=eff_allow_loopback,
                prefer_tailscale=False,
            )

        attempts: list[dict[str, Any]] = []
        is_heartbeat = msg_type == "heartbeat"

        def _make_fresh_envelope_body() -> dict[str, Any] | None:
            # Inside tx_lock: suppress redundant background heartbeat if a priority TX/reply
            # was just flushed to this peer (prevents cross-socket out-of-order seq ReplayError).
            if is_heartbeat and skip_if_tx_busy and _recent_priority_tx(state, target_node_id):
                return None
            env, _ = encrypt_for_peer(state, target_node_id, inner_payload)
            if not is_heartbeat:
                _mark_priority_tx(state, target_node_id)
            return {"envelope": env}

        def _try_direct(
            ep_list: list[dict[str, Any]],
            tier: str,
            base_connect_timeout: float,
            tier_read_timeout: float,
            *,
            fast_multi_connect: bool = False,
        ) -> dict[str, Any] | None:
            ordered_eps = list(ep_list)
            multi = len(ordered_eps) > 1
            if multi:
                # Staggered Happy Eyeballs stateless precheck (NEVER touches tx_seq/encryption!).
                precheck_timeout = (
                    max(0.1, float(connect_timeout))
                    if connect_timeout is not None
                    else (min(base_connect_timeout, self.lan_fast_connect_timeout) if fast_multi_connect else base_connect_timeout)
                )
                winner = happy_eyeballs_precheck(
                    ordered_eps,
                    stagger_seconds=min(HAPPY_EYEBALLS_STAGGER_SECONDS, precheck_timeout * 0.5),
                    timeout=precheck_timeout,
                    allow_loopback=eff_allow_loopback,
                    ca_file=ca_file,
                    health_tracker=self.health_tracker,
                    peer_node_id=target_node_id,
                )
                if winner is not None:
                    win_url = str(winner["url"]).rstrip("/")
                    ordered_eps = [winner["endpoint"]] + [
                        ep for ep in ordered_eps if _endpoint_url_and_host(ep)[0].rstrip("/") != win_url
                    ]
                    attempts.append({
                        "tier": tier,
                        "url": win_url,
                        "precheck_ok": True,
                        "rtt_ms": winner.get("rtt_ms"),
                    })
                else:
                    attempts.append({"tier": tier, "precheck_ok": False, "error": "happy_eyeballs_unreachable"})
                    return None

            for ep in ordered_eps:
                ep_url, host = _endpoint_url_and_host(ep)
                if not ep_url:
                    continue
                if connect_timeout is not None:
                    eff_conn_to = max(0.1, float(connect_timeout))
                elif fast_multi_connect and (multi or is_virtual_bridge_ipv4(host)):
                    eff_conn_to = min(base_connect_timeout, self.lan_fast_connect_timeout)
                else:
                    eff_conn_to = base_connect_timeout
                t_send = time.monotonic()
                try:
                    resp = peer_signed_post(
                        ep_url,
                        "/peer/envelope",
                        _make_fresh_envelope_body,
                        node_id=local_node.node_id,
                        ed25519_priv=ed_priv,
                        connect_timeout=eff_conn_to,
                        read_timeout=tier_read_timeout,
                        allow_loopback=eff_allow_loopback,
                        ca_file=ca_file,
                        tx_lock=tx_lock,
                        skip_if_tx_busy=skip_if_tx_busy,
                    )
                    rtt_ms = round((time.monotonic() - t_send) * 1000.0, 2)
                    if resp.get("skipped_busy"):
                        return {"ok": True, "skipped_busy": True, "active_transport": tier, "inline_replied": False}
                    # Process optional inline encrypted reply (verifying AEAD/signature BEFORE caching last_good_url!).
                    reply_env = resp.get("reply_envelope") if isinstance(resp, dict) else None
                    inline_ok = False
                    verified_peer = False
                    inline_reply_obj: dict[str, Any] | None = None
                    if isinstance(reply_env, dict):
                        try:
                            pt, _ = decrypt_from_peer(
                                state,
                                target_node_id,
                                reply_env,
                                expected_ed25519_pub=target.peer_ed25519_pub or sess_preview.peer_ed25519_pub,
                            )
                            try:
                                parsed_inline = json.loads(pt.decode("utf-8"))
                                if isinstance(parsed_inline, dict):
                                    inline_reply_obj = parsed_inline
                            except (UnicodeDecodeError, ValueError):
                                inline_reply_obj = None
                            handle_incoming_envelope(
                                self.server,
                                target_node_id,
                                pt,
                                reply_env,
                                source_transport=tier,
                                allow_inline_reply=False,
                            )
                            inline_ok = True
                            verified_peer = True
                        except Exception:
                            inline_ok = False
                            verified_peer = False
                            inline_reply_obj = None
                    elif isinstance(resp, dict) and resp.get("ok") is True and resp.get("accepted") is True:
                        # Peer authenticated our Ed25519 signature + decrypted our AEAD envelope and accepted it.
                        verified_peer = True

                    if verified_peer:
                        self.health_tracker.record_success(
                            target_node_id,
                            ep_url,
                            route_kind=tier,
                            rtt_ms=rtt_ms,
                        )
                        attempts.append({"tier": tier, "url": ep_url, "ok": True, "rtt_ms": rtt_ms})
                        self._remember_last_good_url(state, target_node_id, ep_url)
                        fed_store.update_node_transport(target_node_id, tier, last_probe_at=timestamp())
                        out_res: dict[str, Any] = {
                            "ok": True,
                            "active_transport": tier,
                            "endpoint": ep_url,
                            "rtt_ms": rtt_ms,
                            "attempts": attempts,
                            "inline_replied": inline_ok,
                        }
                        if inline_reply_obj is not None:
                            out_res["inline_reply"] = inline_reply_obj
                        return out_res
                    self.health_tracker.record_failure(
                        target_node_id,
                        ep_url,
                        route_kind=tier,
                        error="unverified_peer_reply",
                    )
                    attempts.append({"tier": tier, "url": ep_url, "ok": False, "error": "unverified_peer_reply"})
                    continue
                except PeerReadTimeoutError as exc:
                    # SEC-P0-08: NEVER cache an unverified timed-out endpoint into peer-last-good.json!
                    self.health_tracker.record_failure(
                        target_node_id,
                        ep_url,
                        route_kind=tier,
                        error="read_timeout",
                    )
                    attempts.append({"tier": tier, "url": ep_url, "ok": False, "read_timed_out": True, "error": str(exc)})
                    if last_good_url and ep_url.rstrip("/") == last_good_url.rstrip("/"):
                        delete_last_good_endpoint(state, target_node_id)
                        self.forget_peer(target_node_id)
                    continue
                except PeerHTTPError as exc:
                    self.health_tracker.record_failure(
                        target_node_id,
                        ep_url,
                        route_kind=tier,
                        error=f"http_{exc.status}",
                    )
                    attempts.append({"tier": tier, "url": ep_url, "ok": False, "error": f"PeerHTTPError({exc.status})"})
                    if exc.status in {403, 404}:
                        # Deterministic policy/identity rejection; do not scan remaining endpoints burning tx_seq.
                        return None
                    continue
                except Exception as exc:
                    self.health_tracker.record_failure(
                        target_node_id,
                        ep_url,
                        route_kind=tier,
                        error=type(exc).__name__,
                    )
                    attempts.append({"tier": tier, "url": ep_url, "ok": False, "error": type(exc).__name__})
                    continue
            return None

        if not skip_direct:
            # Tier 1 (v3.6 default): Tailscale direct (encrypted private mesh first, zero manual LAN port config)
            res = _try_direct(
                ts_eps,
                node_federation.TRANSPORT_TAILSCALE_DIRECT,
                self.tailscale_timeout,
                max(eff_read_timeout, self.tailscale_timeout),
                fast_multi_connect=False,
            )
            if res is not None:
                return res
            # Tier 2: LAN direct fallback (fast 0.4s connect pre-check across multi-candidates; long read for commands)
            res = _try_direct(
                lan_eps,
                node_federation.TRANSPORT_LAN_DIRECT,
                self.lan_timeout,
                eff_read_timeout,
                fast_multi_connect=True,
            )
            if res is not None:
                return res

        # Tier 3: Outbound-only E2EE Blind Relay via Rendezvous — strictly honor direct_only / enabled=False!
        cfg = edge_client.read_edge_config(state)
        relay_allowed = (
            cfg.get("relay_profile") != edge_client.RELAY_PROFILE_DIRECT_ONLY
            and bool(cfg.get("enabled"))
        )
        rv_candidates: list[str] = []
        if relay_allowed:
            for raw_rv in (cfg.get("rendezvous_url"), cfg.get("relay_url"), target.rendezvous_url):
                clean_rv = str(raw_rv or "").strip()
                if clean_rv and clean_rv not in rv_candidates:
                    rv_candidates.append(clean_rv)
        for rv_url in rv_candidates:
            t_rv = time.monotonic()
            try:
                client = edge_client.RendezvousClient(
                    rendezvous_url=rv_url,
                    node_id=local_node.node_id,
                    state_dir=state,
                    ca_file=ca_file,
                )
                with tx_lock:
                    relay_env, _ = encrypt_for_peer(state, target_node_id, inner_payload)
                    client.relay_send(target_node_id, relay_env, timeout=10.0)
                rv_rtt_ms = round((time.monotonic() - t_rv) * 1000.0, 2)
                if last_good_url and not skip_direct:
                    # Direct path failed and blind relay succeeded: evict stale last_good_url.
                    delete_last_good_endpoint(state, target_node_id)
                    with self._last_good_lock:
                        self._last_good_urls.pop(str(target_node_id or "").strip().lower(), None)
                self.health_tracker.record_success(
                    target_node_id,
                    rv_url,
                    route_kind=node_federation.TRANSPORT_E2EE_RELAY,
                    rtt_ms=rv_rtt_ms,
                )
                attempts.append({"tier": node_federation.TRANSPORT_E2EE_RELAY, "url": rv_url, "ok": True, "rtt_ms": rv_rtt_ms})
                fed_store.update_node_transport(
                    target_node_id,
                    node_federation.TRANSPORT_E2EE_RELAY,
                    last_probe_at=timestamp(),
                    rendezvous_url=rv_url,
                )
                return {
                    "ok": True,
                    "active_transport": node_federation.TRANSPORT_E2EE_RELAY,
                    "endpoint": rv_url,
                    "rtt_ms": rv_rtt_ms,
                    "attempts": attempts,
                    "inline_replied": False,
                }
            except Exception as exc:
                self.health_tracker.record_failure(
                    target_node_id,
                    rv_url,
                    route_kind=node_federation.TRANSPORT_E2EE_RELAY,
                    error=type(exc).__name__,
                )
                attempts.append(
                    {
                        "tier": node_federation.TRANSPORT_E2EE_RELAY,
                        "url": rv_url,
                        "ok": False,
                        "error": type(exc).__name__,
                    }
                )

        raise Fault(502, f"无法通过 Tailscale、局域网或 E2EE 盲中继送达节点 {target_node_id}")

    def send_command(
        self,
        target_node_id: str,
        kind: str,
        payload: dict[str, Any],
        *,
        sender_actor: str = "owner",
        wait_seconds: float = 15.0,
        allow_loopback: bool | None = None,
        skip_direct: bool = False,
        caller_tier: str | None = None,
    ) -> dict[str, Any]:
        """Send an E2EE-authenticated `node_command` (`discussion_invite`, `discussion_message`, `vault_blob_fetch`, `ping`, etc.) and await its Ed25519-signed `node_reply`."""
        from . import node_federation

        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in COMMAND_KINDS:
            raise Fault(400, f"不支持的跨机指令类型：{kind!r}")
        if not isinstance(payload, dict):
            raise Fault(400, "指令 payload 须为 JSON 对象")

        state = Path(self.server.state)
        fed_store: node_federation.NodeFederationStore = self.server.node_federation
        local_node = node_federation.build_local_hub_identity(self.server)
        target = fed_store.get_node(target_node_id)
        if target is None:
            raise Fault(404, f"找不到目标联邦节点：{target_node_id}")
        if target.revoked_at:
            raise Fault(403, f"目标联邦节点 {target_node_id} 已被吊销")
        sess = e2ee.load_e2ee_session(state, target_node_id)
        if sess is None:
            raise Fault(503, f"目标 E2EE 节点 {target_node_id} 缺少本地加密会话")

        t0 = time.monotonic()
        eff_wait = max(0.5, min(float(wait_seconds), MAX_COMMAND_READ_TIMEOUT))
        enqueued = fed_store.enqueue_envelope(
            target_node_id=target_node_id,
            sender_actor=sender_actor,
            kind=clean_kind,
            payload=payload,
            target_actor=target.paired_actor,
        )
        cmd_envelope: dict[str, Any] = {
            "type": "node_command",
            "envelope_id": enqueued["envelope_id"],
            "kind": clean_kind,
            "from_node": local_node.node_id,
            "sender_actor": sender_actor,
            "payload": payload,
            "sent_at": timestamp(),
        }
        if caller_tier:
            cmd_envelope["caller_tier"] = str(caller_tier).strip().lower()

        delivery = self.send_envelope(
            target_node_id,
            cmd_envelope,
            allow_loopback=allow_loopback,
            skip_direct=skip_direct,
            read_timeout=min(eff_wait + 2.0, MAX_COMMAND_READ_TIMEOUT),
        )
        active_transport = str(delivery.get("active_transport") or target.active_transport or "")
        remaining = 0.0 if delivery.get("inline_replied") else max(0.0, eff_wait - (time.monotonic() - t0))
        final = fed_store.wait_for_reply(enqueued["envelope_id"], wait_seconds=remaining)
        latency_ms = int(round((time.monotonic() - t0) * 1000.0))

        receipt = final.get("receipt") if isinstance(final.get("receipt"), dict) else None
        reply_obj = final.get("reply") if isinstance(final.get("reply"), dict) else {}
        verified_sig = False
        if receipt and receipt.get("device_public_key") and receipt.get("device_signature"):
            expected_pub = (target.peer_ed25519_pub or sess.peer_ed25519_pub or "").strip().lower()
            pub_ok = (not expected_pub) or (str(receipt["device_public_key"]).strip().lower() == expected_pub)
            verified_sig = pub_ok and node_federation.verify_node_reply_signature(
                receipt["device_public_key"],
                receipt["device_signature"],
                final["envelope_id"],
                target_node_id,
                final["status"],
                reply_obj,
            )

        final_status = str(final.get("status") or "pending")
        resp_ok = final_status == "replied"
        policy_denied = bool(reply_obj.get("policy_denied")) or (final_status == "rejected")
        error_msg = str(reply_obj.get("error") or "")
        if final_status == "pending":
            final_status = "timeout"
            error_msg = error_msg or f"等待节点 {target_node_id} 响应 {clean_kind} 超时"

        out: dict[str, Any] = {
            "ok": resp_ok,
            "node_id": target_node_id,
            "kind": clean_kind,
            "active_transport": active_transport,
            "envelope_id": final["envelope_id"],
            "status": final_status,
            "latency_ms": latency_ms,
            "verified_signature": verified_sig,
            "reply": reply_obj,
            "receipt": receipt,
            "attempts": delivery.get("attempts", []),
        }
        if policy_denied:
            out["policy_denied"] = True
        if error_msg:
            out["error"] = error_msg
        return out

    def send_heartbeat(self, target_node_id: str, *, skip_if_tx_busy: bool = False) -> dict[str, Any]:
        from . import node_federation

        local_node = node_federation.build_local_hub_identity(self.server)
        payload: dict[str, Any] = {
            "type": "heartbeat",
            "node_id": local_node.node_id,
            "display_name": local_node.display_name,
            "form_id": local_node.form_id,
            "role_title": local_node.role_title,
            "visual_preset": local_node.visual_preset,
            "persona_meta": local_node.persona_meta,
            "hostname": local_node.hostname,
            "os_family": local_node.os_family,
            "local_agents": local_node.local_agents,
            "candidate_endpoints": self._local_candidate_endpoints(),
            "at": timestamp(),
        }
        if isinstance(local_node.agent_card, dict) and local_node.agent_card:
            payload["agent_card"] = local_node.agent_card
        eng = getattr(self.server, "sync_engine", None)
        if eng is None:
            getter = getattr(self.server, "get_sync_engine", None)
            if callable(getter):
                try:
                    eng = getter()
                except Exception:
                    eng = None
        if eng is None and hasattr(self.server, "state") and hasattr(self.server, "node_federation"):
            try:
                from .sync_engine import SyncEngine

                eng = SyncEngine(
                    Path(self.server.state),
                    federation_store=self.server.node_federation,
                    peer_transport=self,
                    local_node_id=local_node.node_id,
                    event_bus=getattr(self.server, "event_bus", None),
                    store=getattr(self.server, "store", None),
                )
                self.server.sync_engine = eng
            except Exception:
                eng = None
        if eng is not None and hasattr(eng, "build_sync_digests_for_peer"):
            try:
                peer_node = self.server.node_federation.get_node(target_node_id)
                peer_tier = peer_node.trust_tier if peer_node is not None else node_federation.DEFAULT_TRUST_TIER
                digests = eng.build_sync_digests_for_peer(target_node_id, peer_tier)
                if digests:
                    payload["sync_proto"] = 1
                    payload["sync_digests"] = digests
            except Exception:
                pass
        return self.send_envelope(target_node_id, payload, skip_if_tx_busy=skip_if_tx_busy)

    def send_heartbeats_once(self) -> dict[str, dict[str, Any]]:
        from . import node_federation

        state = Path(self.server.state)
        # Detect local interface set changes (e.g. Wi-Fi roam / VPN toggle) and clear stale cooldowns.
        try:
            cur_sig = tuple(sorted(self._local_lan_ips()))
            if self._last_iface_signature and cur_sig != self._last_iface_signature:
                self.health_tracker.reset_cooldowns()
            self._last_iface_signature = cur_sig
        except Exception:
            pass

        sessions = e2ee.list_e2ee_sessions(state)
        results: dict[str, dict[str, Any]] = {}
        now_mono = time.monotonic()
        for peer_id in list(sessions.keys()):
            if self._stop.is_set():
                break
            peer_node = self.server.node_federation.get_node(peer_id)
            if peer_node is None or peer_node.revoked_at:
                continue
            # If peer fell back to blind relay, periodically probe direct paths with hysteresis to self-heal.
            if peer_node.active_transport == node_federation.TRANSPORT_E2EE_RELAY and peer_node.candidate_endpoints:
                last_probe = self._last_upgrade_probe_at.get(peer_id, 0.0)
                if (now_mono - last_probe) >= DIRECT_UPGRADE_PROBE_INTERVAL_SECONDS:
                    self._last_upgrade_probe_at[peer_id] = now_mono
                    try:
                        self.probe_direct_upgrade_for_peer(peer_id)
                    except Exception:
                        pass
            try:
                results[peer_id] = self.send_heartbeat(peer_id, skip_if_tx_busy=True)
            except Exception as exc:
                results[peer_id] = {"ok": False, "error": str(exc)}
        return results

    def trigger_heartbeat_now(self) -> None:
        self._wake.set()

    def start_heartbeat_loop(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._wake.clear()
        self._thread = threading.Thread(
            target=self._heartbeat_loop,
            name="avalon-peer-heartbeat",
            daemon=True,
        )
        self._thread.start()

    def stop_heartbeat_loop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=self.heartbeat_interval)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.send_heartbeats_once()
            except Exception:
                pass
