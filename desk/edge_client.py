"""Outbound-Only Local Edge Tunnel Client, Rendezvous Client & E2EE Blind Relay Worker.

Runs inside local Avalon with ZERO public inbound ports:
1. Legacy outbound tunnel (`EdgeClient`) connecting to `desk/edge_relay.py` for OAuth 2.1 MCP & webhooks.
2. v3.3 `RendezvousClient` & `RendezvousWorker` for Ed25519-authenticated Rendezvous pairing,
   endpoint resolution, and E2EE blind ciphertext mailbox polling.
3. Cross-process runtime visibility via atomic `<state>/edge-runtime.json` (`0o600`) and
   persistent owner config `<state>/edge-config.json` (`0o600`).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import secrets
import ssl
import tempfile
import threading
import time
from typing import Any, Callable
from urllib import error, parse, request
from urllib.parse import urlsplit

from . import e2ee
from .edge_relay import compute_edge_signature
from .federation_endpoints import FORBIDDEN_LOOPBACK_PORTS, validate_external_host_ssrf
from .fs_compat import atomic_replace, ensure_private_dir, ensure_private_file_permissions
from .handoff_mcp import (
    DEFAULT_PROTOCOL_VERSION,
    INSTRUCTIONS,
    PROMPTS,
    RESOURCE_TEMPLATES,
    ResourceForbiddenError,
    ResourceNotFoundError,
    SUPPORTED_PROTOCOL_VERSIONS,
    TOOLS,
    ToolValidationError,
    get_mcp_prompt,
    list_mcp_resources,
    read_mcp_resource,
)
from .public_text import PRIVATE_MATERIAL
from .store import Fault, timestamp


DEFAULT_LOCAL_MCP_URL = "http://127.0.0.1:8775/mcp"
EDGE_CONFIG_FILE = "edge-config.json"
EDGE_RUNTIME_FILE = "edge-runtime.json"
DEFAULT_RUNTIME_STALE_SECONDS = 90.0

OFFICIAL_RENDEZVOUS_ENV = "AVALON_OFFICIAL_RENDEZVOUS_URL"
RELAY_PROFILE_DIRECT_ONLY = "direct_only"
RELAY_PROFILE_OFFICIAL_PUBLIC = "official_public"
RELAY_PROFILE_CUSTOM = "custom"
VALID_RELAY_PROFILES = frozenset({
    RELAY_PROFILE_DIRECT_ONLY,
    RELAY_PROFILE_OFFICIAL_PUBLIC,
    RELAY_PROFILE_CUSTOM,
})

DEFAULT_READ_TOOLS = frozenset({
    "relay_whoami",
    "project_memory_list",
    "handoff_inbox",
    "roundtable_list",
    "roundtable_read",
})
DEFAULT_WRITE_TOOLS = frozenset({
    "handoff_create",
    "handoff_take",
    "handoff_request_context",
    "handoff_deliver_context",
    "handoff_finish",
    "roundtable_speak",
})
ALLOWED_RPC_METHODS = frozenset({
    "initialize",
    "ping",
    "notifications/initialized",
    "tools/list",
    "tools/call",
    "resources/list",
    "resources/templates/list",
    "resources/read",
    "prompts/list",
    "prompts/get",
})
TOOL_REQUIRED_SCOPE = {
    **{name: "mcp:read" for name in DEFAULT_READ_TOOLS},
    **{name: "mcp:tools" for name in DEFAULT_WRITE_TOOLS},
}

_RUNTIME_LOCK = threading.Lock()
_ACTIVE_CLIENTS: dict[str, "EdgeClient"] = {}


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("edge client refuses HTTP redirects to protect credentials")


class RendezvousHTTPError(RuntimeError):
    """Raised when the Rendezvous server returns a non-2xx HTTP status."""

    def __init__(self, status: int, message: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message
        self.payload = payload or {}


def _validate_edge_url(edge_url: str, *, resolve_dns: bool = True, resolver=None) -> str:
    parsed = urlsplit(edge_url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("edge_url 必须为合法的 http/https 地址")
    if parsed.username or parsed.password:
        raise ValueError("edge_url 不允许包含内嵌凭据")
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise ValueError("edge_url 端口格式无效") from None
    if not 1 <= port <= 65535:
        raise ValueError("edge_url 端口超出合法范围")
    is_literal_loopback = host in {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme == "http" and not is_literal_loopback:
        raise ValueError("非本机回环测试地址的 edge_url 必须使用 https")
    validate_external_host_ssrf(
        host,
        port,
        allow_loopback=True,
        allow_private_ip=True,
        resolve_dns=resolve_dns,
        resolver=resolver,
        forbidden_loopback_ports=_FORBIDDEN_LOOPBACK_RENDEZVOUS_PORTS,
    )
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"


_FORBIDDEN_LOOPBACK_RENDEZVOUS_PORTS = FORBIDDEN_LOOPBACK_PORTS


def validate_rendezvous_url(
    raw_url: str | None,
    *,
    allow_insecure_http: bool = False,
    allow_loopback: bool = True,
    allow_private_ip: bool = True,
    resolve_dns: bool = True,
    resolver=None,
) -> str:
    """Validate an http(s):// Rendezvous/Relay URL (blocking metadata/DNS-rebind/internal-port SSRF) or empty string."""
    if raw_url is None:
        return ""
    if not isinstance(raw_url, str):
        raise ValueError("rendezvous_url 必须为字符串")
    text = raw_url.strip()
    if not text:
        return ""
    if len(text) > 512 or any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        raise ValueError("rendezvous_url 含非法空白或控制字符")
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError("rendezvous_url 必须为合法的 http:// 或 https:// 地址")
    if parsed.username or parsed.password:
        raise ValueError("rendezvous_url 不允许包含内嵌凭据")
    if parsed.query or parsed.fragment:
        raise ValueError("rendezvous_url 不应包含查询参数或锚点片段")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise ValueError("rendezvous_url 端口格式无效") from None
    if not 1 <= port <= 65535:
        raise ValueError("rendezvous_url 端口超出合法范围")

    host = parsed.hostname.strip().lower()
    if "%" in host:
        raise ValueError("rendezvous_url 不允许包含区域标识符")

    is_literal_loopback = host == "localhost" or host.endswith(".localhost")
    try:
        lit_ip = ipaddress.ip_address(host)
        if isinstance(lit_ip, ipaddress.IPv6Address) and lit_ip.ipv4_mapped is not None:
            lit_ip = lit_ip.ipv4_mapped
        if lit_ip.is_loopback:
            is_literal_loopback = True
    except ValueError:
        pass

    validate_external_host_ssrf(
        host,
        port,
        allow_loopback=allow_loopback,
        allow_private_ip=allow_private_ip,
        resolve_dns=resolve_dns,
        resolver=resolver,
        forbidden_loopback_ports=_FORBIDDEN_LOOPBACK_RENDEZVOUS_PORTS,
    )

    if parsed.scheme == "http" and not is_literal_loopback and not allow_insecure_http:
        raise ValueError("非本机回环的 rendezvous_url 必须使用 https://")

    return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"


def _validate_loopback_mcp_url(mcp_url: str) -> str:
    parsed = urlsplit(mcp_url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("local_mcp_url 必须仅指向本机回环地址 (127.0.0.1 / localhost)")
    return mcp_url.strip()


def mask_edge_url(edge_url: str | None) -> str | None:
    if not edge_url:
        return None
    parsed = urlsplit(edge_url)
    if not parsed.scheme or not parsed.netloc:
        return None
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{host}{port}{parsed.path.rstrip('/')}"


def _scrub_error(text: str) -> str:
    if PRIVATE_MATERIAL.search(text):
        return PRIVATE_MATERIAL.sub("[REDACTED]", text)
    return text[:400]


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    ensure_private_dir(path.parent, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"拒绝通过符号链接写入 {path.name}")
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        ensure_private_file_permissions(tmp_name, 0o600)
        atomic_replace(tmp_name, path)
        ensure_private_file_permissions(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _is_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "posix":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    # Windows fallback using kernel32 OpenProcess when available.
    try:
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    except Exception:
        return True


def _parse_iso_epoch(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def get_official_rendezvous_url() -> str:
    """Return validated read-only official public Rendezvous URL from env (default '')."""
    raw = os.environ.get(OFFICIAL_RENDEZVOUS_ENV, "").strip()
    if not raw:
        return ""
    try:
        return validate_rendezvous_url(raw)
    except ValueError:
        return ""


def read_edge_config(state: str | Path | None) -> dict[str, Any]:
    """Read `<state>/edge-config.json` (with fallback to legacy `<state>/edge.json`)."""
    official_url = get_official_rendezvous_url()
    result: dict[str, Any] = {
        "relay_profile": RELAY_PROFILE_DIRECT_ONLY,
        "rendezvous_url": "",
        "relay_url": "",
        "official_rendezvous_url": official_url,
        "official_rendezvous_available": bool(official_url),
        "enabled": False,
        "updated_at": None,
    }
    if state is None:
        return result
    state_path = Path(state)
    cfg_path = state_path / EDGE_CONFIG_FILE
    if cfg_path.is_file() and not cfg_path.is_symlink():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict):
            raw_profile = str(data.get("relay_profile") or "").strip().lower()
            rv = mask_edge_url(str(data.get("rendezvous_url") or "")) or ""
            rl = mask_edge_url(str(data.get("relay_url") or "")) or rv
            if raw_profile not in VALID_RELAY_PROFILES:
                raw_profile = RELAY_PROFILE_CUSTOM if (rv or rl) else RELAY_PROFILE_DIRECT_ONLY
            result["relay_profile"] = raw_profile
            if raw_profile == RELAY_PROFILE_DIRECT_ONLY:
                result["rendezvous_url"] = ""
                result["relay_url"] = ""
                result["enabled"] = False
            elif raw_profile == RELAY_PROFILE_OFFICIAL_PUBLIC:
                result["rendezvous_url"] = official_url
                result["relay_url"] = official_url
                result["enabled"] = bool(official_url) and bool(data.get("enabled", True))
            else:
                result["rendezvous_url"] = rv
                result["relay_url"] = rl
                result["enabled"] = bool(data.get("enabled", bool(rv or rl))) and bool(rv or rl)
            if isinstance(data.get("updated_at"), str):
                result["updated_at"] = data["updated_at"]
            return result

    legacy = _load_edge_config(state_path)
    if legacy and legacy.get("edge_url"):
        masked = mask_edge_url(str(legacy.get("edge_url"))) or ""
        result["relay_url"] = masked
        result["rendezvous_url"] = mask_edge_url(str(legacy.get("rendezvous_url") or "")) or ""
        result["enabled"] = bool(masked or result["rendezvous_url"])
        result["relay_profile"] = RELAY_PROFILE_CUSTOM if result["enabled"] else RELAY_PROFILE_DIRECT_ONLY
    return result


def write_edge_config(
    state: str | Path,
    *,
    rendezvous_url: str = "",
    relay_url: str | None = None,
    enabled: bool | None = None,
    relay_profile: str | None = None,
) -> dict[str, Any]:
    """Validate and atomically persist `<state>/edge-config.json` (`0o600`)."""
    official_url = get_official_rendezvous_url()
    if relay_profile is not None:
        clean_profile = str(relay_profile).strip().lower()
        if clean_profile not in VALID_RELAY_PROFILES:
            raise ValueError(
                f"relay_profile 须为 {', '.join(sorted(VALID_RELAY_PROFILES))} 之一"
            )
    else:
        clean_profile = ""

    clean_rv = validate_rendezvous_url(rendezvous_url)
    clean_rl = clean_rv if relay_url is None else validate_rendezvous_url(relay_url)
    if not clean_rl and clean_rv:
        clean_rl = clean_rv

    if not clean_profile:
        clean_profile = RELAY_PROFILE_CUSTOM if (clean_rv or clean_rl) else RELAY_PROFILE_DIRECT_ONLY

    if clean_profile == RELAY_PROFILE_DIRECT_ONLY:
        clean_rv = ""
        clean_rl = ""
        is_enabled = False
    elif clean_profile == RELAY_PROFILE_OFFICIAL_PUBLIC:
        clean_rv = official_url
        clean_rl = official_url
        is_enabled = bool(official_url) if enabled is None else (bool(enabled) and bool(official_url))
    else:
        is_enabled = bool(clean_rv or clean_rl) if enabled is None else (bool(enabled) and bool(clean_rv or clean_rl))

    persisted = {
        "relay_profile": clean_profile,
        "rendezvous_url": clean_rv,
        "relay_url": clean_rl,
        "enabled": is_enabled,
        "updated_at": timestamp(),
    }
    _atomic_write_json(Path(state) / EDGE_CONFIG_FILE, persisted)
    return {
        **persisted,
        "official_rendezvous_url": official_url,
        "official_rendezvous_available": bool(official_url),
    }


def write_edge_runtime_status(
    state: str | Path | None,
    *,
    connected: bool,
    transport: str = "edge-outbound",
    rendezvous_url: str | None = None,
    edge_url: str | None = None,
    node_id: str | None = None,
    mode: str = "edge-outbound",
    last_poll_at: str | None = None,
    pid: int | None = None,
    allowed_tools: list[str] | None = None,
    updated_at: str | None = None,
) -> None:
    """Atomically write `<state>/edge-runtime.json` (`0o600`) for cross-process status reads."""
    if state is None:
        return
    now_epoch = time.time()
    now_iso = updated_at or timestamp(now_epoch)
    payload: dict[str, Any] = {
        "pid": os.getpid() if pid is None else int(pid),
        "connected": bool(connected),
        "transport": str(transport or ""),
        "rendezvous_url": mask_edge_url(rendezvous_url) or "",
        "edge_url": mask_edge_url(edge_url or rendezvous_url) or "",
        "node_id": str(node_id or ""),
        "mode": str(mode or "edge-outbound"),
        "last_poll_at": last_poll_at,
        "updated_at": now_iso,
        "updated_epoch": now_epoch,
    }
    if allowed_tools is not None:
        payload["allowed_tools"] = list(allowed_tools)
    try:
        _atomic_write_json(Path(state) / EDGE_RUNTIME_FILE, payload)
    except OSError:
        pass


def read_edge_runtime_status(
    state: str | Path | None,
    *,
    stale_seconds: float = DEFAULT_RUNTIME_STALE_SECONDS,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Read `<state>/edge-runtime.json` and assess PID liveness + freshness."""
    if state is None:
        return None
    rt_path = Path(state) / EDGE_RUNTIME_FILE
    if not rt_path.is_file() or rt_path.is_symlink():
        return None
    try:
        data = json.loads(rt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    ref_now = time.time() if now is None else float(now)
    updated_epoch = _parse_iso_epoch(data.get("updated_epoch"))
    if updated_epoch is None:
        updated_epoch = _parse_iso_epoch(data.get("updated_at"))
    fresh = updated_epoch is not None and (ref_now - updated_epoch) <= max(1.0, float(stale_seconds))
    pid = data.get("pid")
    alive = _is_pid_alive(pid)
    live = bool(alive and fresh)

    return {
        "pid": pid if isinstance(pid, int) else None,
        "alive": alive,
        "fresh": fresh,
        "live": live,
        "connected": bool(data.get("connected")) and live,
        "transport": str(data.get("transport") or ""),
        "rendezvous_url": mask_edge_url(str(data.get("rendezvous_url") or "")) or "",
        "edge_url": mask_edge_url(str(data.get("edge_url") or data.get("rendezvous_url") or "")) or "",
        "node_id": str(data.get("node_id") or "") or None,
        "mode": str(data.get("mode") or "edge-outbound"),
        "last_poll_at": data.get("last_poll_at"),
        "updated_at": data.get("updated_at"),
        "allowed_tools": data.get("allowed_tools") if isinstance(data.get("allowed_tools"), list) else None,
    }


class EdgeClient:
    """Outbound-only worker connecting local Avalon to a public Edge Relay."""

    def __init__(
        self,
        *,
        edge_url: str,
        node_id: str,
        node_secret: str,
        local_mcp_url: str = DEFAULT_LOCAL_MCP_URL,
        local_actor_token: str | None = None,
        mcp_bridge: Any = None,
        allowed_tools: set[str] | frozenset[str] | None = None,
        webhook_handler: Callable[[dict], dict | None] | None = None,
        state: Path | None = None,
        poll_wait: float = 10.0,
    ):
        self.edge_url = _validate_edge_url(edge_url)
        self.node_id = node_id.strip()
        if not self.node_id:
            raise ValueError("node_id 不能为空")
        self._node_secret = node_secret
        if not self._node_secret:
            raise ValueError("node_secret 不能为空")
        self.local_mcp_url = _validate_loopback_mcp_url(local_mcp_url)
        self._local_actor_token = local_actor_token
        self.mcp_bridge = mcp_bridge
        self.allowed_tools = frozenset(DEFAULT_READ_TOOLS if allowed_tools is None else allowed_tools)
        self.webhook_handler = webhook_handler
        self.state = Path(state) if state is not None else None
        self.poll_wait = max(0.05, min(float(poll_wait), 25.0))
        self._opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.connected = False
        self.last_poll_at: str | None = None
        self.last_error: str | None = None
        self.processed_envelopes = 0
        self.denied_envelopes = 0
        self.received_webhooks: list[dict] = []

    def _persist_runtime(self) -> None:
        if self.state is None:
            return
        with self._lock:
            connected = self.connected
            last_poll = self.last_poll_at
        write_edge_runtime_status(
            self.state,
            connected=connected,
            transport="edge-outbound",
            rendezvous_url=self.edge_url,
            edge_url=self.edge_url,
            node_id=self.node_id,
            mode="edge-outbound",
            last_poll_at=last_poll,
            allowed_tools=sorted(self.allowed_tools),
        )

    def _signed_post(self, path: str, payload: dict, *, timeout: float = 30.0) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        ts = str(int(time.time()))
        sig = compute_edge_signature(self._node_secret, "POST", path, ts, body)
        req = request.Request(
            f"{self.edge_url}{path}",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Avalon-Node": self.node_id,
                "X-Avalon-Timestamp": ts,
                "X-Avalon-Signature": sig,
            },
        )
        with self._opener.open(req, timeout=timeout) as resp:
            raw = resp.read(512 * 1024)
            return json.loads(raw.decode("utf-8")) if raw else {}

    def _authorize_mcp(self, rpc: dict, scopes: list[str]) -> tuple[bool, str]:
        method = rpc.get("method")
        if method not in ALLOWED_RPC_METHODS:
            return False, f"RPC method '{method}' denied by local Avalon allowlist"
        scope_set = set(scopes)
        if method in {"resources/list", "resources/templates/list", "resources/read", "prompts/list", "prompts/get"}:
            if not (scope_set & {"mcp:read", "mcp:tools", "roundtable:read", "handoff:read"}):
                return False, f"OAuth scope insufficient for MCP method '{method}'"
            return True, ""
        if method == "tools/call":
            params = rpc.get("params") if isinstance(rpc.get("params"), dict) else {}
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or tool_name not in self.allowed_tools:
                return False, f"MCP tool '{tool_name}' denied by local mandate allowlist"
            needed = TOOL_REQUIRED_SCOPE.get(tool_name, "mcp:tools")
            if needed == "mcp:read":
                if not (scope_set & {"mcp:read", "mcp:tools", "roundtable:read", "handoff:read"}):
                    return False, f"OAuth scope insufficient for read tool '{tool_name}'"
            elif "mcp:tools" not in scope_set:
                if tool_name.startswith("handoff_") and "handoff:write" in scope_set:
                    pass
                elif tool_name.startswith("roundtable_") and "roundtable:write" in scope_set:
                    pass
                else:
                    return False, f"OAuth scope insufficient for write tool '{tool_name}'"
        return True, ""

    def _dispatch_via_bridge(self, rpc: dict) -> tuple[int, dict, dict]:
        method = rpc["method"]
        req_id = rpc.get("id")
        params = rpc.get("params") if isinstance(rpc.get("params"), dict) else {}
        if method == "ping":
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {}}, {}
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return (
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": version,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                            "prompts": {"listChanged": False},
                        },
                        "serverInfo": {"name": "avalon-relaydesk-edge", "version": "3.5.4"},
                        "instructions": INSTRUCTIONS,
                    },
                },
                {"MCP-Protocol-Version": version},
            )
        if method == "tools/list":
            visible = [tool for tool in TOOLS if tool["name"] in self.allowed_tools]
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": visible}}, {}
        if method == "resources/list":
            if params.get("cursor") is not None:
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "资源列表只有一页"}}, {}
            resources = list_mcp_resources(state_dir=self.state)
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}}, {}
        if method == "resources/templates/list":
            if params.get("cursor") is not None:
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "资源模板列表只有一页"}}, {}
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": RESOURCE_TEMPLATES}}, {}
        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri.strip():
                return (
                    200,
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "resources/read 必须提供有效的 uri 字符串"}},
                    {},
                )
            try:
                res = read_mcp_resource(self.mcp_bridge, uri.strip(), state_dir=self.state)
                return 200, {"jsonrpc": "2.0", "id": req_id, "result": res}, {}
            except ToolValidationError as exc:
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": _scrub_error(str(exc))}}, {}
            except ResourceNotFoundError as exc:
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32002, "message": _scrub_error(str(exc))}}, {}
            except ResourceForbiddenError as exc:
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32003, "message": _scrub_error(str(exc))}}, {}
            except Exception as exc:
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": _scrub_error(str(exc))}}, {}
        if method == "prompts/list":
            if params.get("cursor") is not None:
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "提示词列表只有一页"}}, {}
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": PROMPTS}}, {}
        if method == "prompts/get":
            prompt_name = params.get("name")
            if not isinstance(prompt_name, str) or not prompt_name.strip():
                return (
                    200,
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "prompts/get 必须提供有效的 name"}},
                    {},
                )
            try:
                res = get_mcp_prompt(prompt_name.strip(), params.get("arguments"))
                return 200, {"jsonrpc": "2.0", "id": req_id, "result": res}, {}
            except ToolValidationError as exc:
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": _scrub_error(str(exc))}}, {}
            except Exception as exc:
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": _scrub_error(str(exc))}}, {}
        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                value = self.mcp_bridge.call(tool_name, tool_args)
                return (
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                            "structuredContent": value,
                            "isError": False,
                        },
                    },
                    {},
                )
            except Exception as exc:
                return (
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": _scrub_error(str(exc))}],
                            "isError": True,
                        },
                    },
                    {},
                )
        return 200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}}, {}

    def _dispatch_via_local_http(self, rpc: dict) -> tuple[int, dict, dict]:
        body = json.dumps(rpc, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._local_actor_token:
            headers["Authorization"] = f"Bearer {self._local_actor_token}"
        req = request.Request(self.local_mcp_url, data=body, method="POST", headers=headers)
        try:
            with self._opener.open(req, timeout=15.0) as resp:
                raw = resp.read(512 * 1024)
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                # Filter tools/list response to strictly match local allowed_tools!
                if rpc.get("method") == "tools/list" and isinstance(parsed, dict):
                    res = parsed.get("result")
                    if isinstance(res, dict) and isinstance(res.get("tools"), list):
                        res["tools"] = [t for t in res["tools"] if t.get("name") in self.allowed_tools]
                extra = {}
                proto = resp.headers.get("MCP-Protocol-Version")
                if proto:
                    extra["MCP-Protocol-Version"] = proto
                return resp.status, parsed, extra
        except error.HTTPError as exc:
            raw = exc.read(65536)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                parsed = {"error": _scrub_error(f"local MCP HTTP {exc.code}")}
            return exc.code, parsed, {}
        except OSError as exc:
            return (
                502,
                {
                    "jsonrpc": "2.0",
                    "id": rpc.get("id"),
                    "error": {"code": -32002, "message": _scrub_error(f"local MCP unreachable: {exc}")},
                },
                {},
            )

    def handle_envelope(self, envelope: dict) -> dict | None:
        kind = envelope.get("kind")
        envelope_id = envelope.get("envelope_id", "")
        if kind == "mcp":
            rpc = envelope.get("payload")
            if not isinstance(rpc, dict):
                return {"envelope_id": envelope_id, "status": 400, "body": {"error": "invalid mcp payload"}, "headers": {}}
            scopes = envelope.get("scopes") or []
            allowed, reason = self._authorize_mcp(rpc, scopes)
            if not allowed:
                with self._lock:
                    self.denied_envelopes += 1
                return {
                    "envelope_id": envelope_id,
                    "status": 403,
                    "body": {
                        "jsonrpc": "2.0",
                        "id": rpc.get("id"),
                        "error": {"code": -32003, "message": reason},
                    },
                    "headers": {},
                }
            if rpc.get("method") == "notifications/initialized" and rpc.get("id") is None:
                return None
            if self.mcp_bridge is not None:
                status, body, headers = self._dispatch_via_bridge(rpc)
            else:
                status, body, headers = self._dispatch_via_local_http(rpc)
            with self._lock:
                self.processed_envelopes += 1
            return {"envelope_id": envelope_id, "status": status, "body": body, "headers": headers}

        if kind in {"webhook_email", "webhook_bot"}:
            with self._lock:
                self.processed_envelopes += 1
                self.received_webhooks.append(
                    {
                        "envelope_id": envelope_id,
                        "kind": kind,
                        "source": envelope.get("source", "external"),
                        "received_at": envelope.get("received_at"),
                    }
                )
            if self.webhook_handler is not None:
                self.webhook_handler(envelope)
            return None

        with self._lock:
            self.denied_envelopes += 1
        return None

    def poll_once(self, *, wait: float | None = None, max_items: int = 16) -> int:
        """Perform one outbound poll cycle and reply to any synchronous MCP envelopes."""
        wait_s = self.poll_wait if wait is None else wait
        response = self._signed_post(
            "/edge/poll",
            {"wait": wait_s, "max_items": max_items},
            timeout=wait_s + 10.0,
        )
        with self._lock:
            self.connected = True
            self.last_poll_at = timestamp()
            self.last_error = None
        self._persist_runtime()
        envelopes = response.get("envelopes") or []
        handled = 0
        for env in envelopes:
            reply = self.handle_envelope(env)
            handled += 1
            if reply is not None:
                self._signed_post("/edge/reply", reply, timeout=10.0)
        return handled

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        with _RUNTIME_LOCK:
            _ACTIVE_CLIENTS[self.node_id] = self
        self._thread = threading.Thread(target=self._run_loop, name=f"edge-client-{self.node_id}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        with self._lock:
            self.connected = False
        self._persist_runtime()
        with _RUNTIME_LOCK:
            if _ACTIVE_CLIENTS.get(self.node_id) is self:
                _ACTIVE_CLIENTS.pop(self.node_id, None)

    def _run_loop(self) -> None:
        backoff = 0.25
        while not self._stop.is_set():
            try:
                self.poll_once(wait=self.poll_wait)
                backoff = 0.25
            except Exception as exc:
                with self._lock:
                    self.connected = False
                    self.last_error = _scrub_error(f"{type(exc).__name__}: {exc}")
                self._persist_runtime()
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 5.0)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "node_id": self.node_id,
                "edge_url": mask_edge_url(self.edge_url),
                "connected": self.connected,
                "last_poll_at": self.last_poll_at,
                "processed_envelopes": self.processed_envelopes,
                "denied_envelopes": self.denied_envelopes,
                "allowed_tools": sorted(self.allowed_tools),
            }


# ---------------------------------------------------------------------------
# v3.3 Rendezvous & E2EE Blind Relay Client + Outbound Worker
# ---------------------------------------------------------------------------

class RendezvousClient:
    """Ed25519-authenticated client for Official Rendezvous & E2EE Blind Relay Server."""

    def __init__(
        self,
        *,
        rendezvous_url: str,
        node_id: str,
        ed25519_priv: Any = None,
        state_dir: str | Path | None = None,
        ca_file: str | Path | None = None,
    ) -> None:
        clean_url = validate_rendezvous_url(rendezvous_url)
        if not clean_url:
            raise ValueError("rendezvous_url 不能为空")
        self.rendezvous_url = clean_url
        self.node_id = str(node_id or "").strip().lower()
        if not self.node_id:
            raise ValueError("node_id 不能为空")
        self.state_dir = Path(state_dir) if state_dir is not None else None
        if ed25519_priv is not None:
            self._priv = ed25519_priv
        elif self.state_dir is not None:
            self._priv = e2ee.load_or_create_identity_key(self.state_dir, create=True)
        else:
            raise ValueError("ed25519_priv or state_dir is required")
        self.ed25519_pub = e2ee.identity_public_hex(self._priv)
        self.ca_file = Path(ca_file) if ca_file else None
        self._opener = self._build_opener()

    def _build_opener(self):
        handlers: list[Any] = [request.ProxyHandler({}), _NoRedirect()]
        if self.ca_file is not None and self.ca_file.is_file():
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.load_verify_locations(cafile=str(self.ca_file))
            handlers.append(request.HTTPSHandler(context=ctx))
        return request.build_opener(*handlers)

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        query: str = "",
        timeout: float = 15.0,
        use_query_auth: bool = False,
    ) -> dict[str, Any]:
        body = b""
        headers: dict[str, str] = {"Accept": "application/json"}
        if method == "POST":
            body = json.dumps({} if payload is None else payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        final_query = query
        if use_query_auth and method == "GET":
            ts = str(int(time.time()))
            req_nonce = secrets.token_hex(16)
            sig = e2ee.sign_bytes(
                self._priv,
                e2ee.canonical_request_bytes(
                    "GET",
                    path,
                    ts,
                    b"",
                    query=query,
                    node_id=self.node_id,
                    nonce=req_nonce,
                ),
            )
            auth_qs = parse.urlencode({
                "node_id": self.node_id,
                "pub_key": self.ed25519_pub,
                "ts": ts,
                "nonce": req_nonce,
                "sig": sig,
            })
            final_query = f"{query}&{auth_qs}" if query else auth_qs
        else:
            headers.update(
                e2ee.sign_rendezvous_headers(
                    self._priv,
                    node_id=self.node_id,
                    method=method,
                    path=path,
                    body=body,
                    query=query,
                )
            )

        url = f"{self.rendezvous_url}{path}" + (f"?{final_query}" if final_query else "")
        req = request.Request(url, data=(body if method == "POST" else None), headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read(512 * 1024)
                return json.loads(raw.decode("utf-8")) if raw else {}
        except error.HTTPError as exc:
            raw = exc.read(65536)
            exc.close()
            try:
                err_obj = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                err_obj = {}
            msg = str(err_obj.get("error") or f"Rendezvous HTTP {exc.code}")
            raise RendezvousHTTPError(exc.code, msg, err_obj) from None

    def register(
        self,
        *,
        display_name: str = "",
        form_id: str = "knight",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        endpoints: list[dict[str, Any]] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "node_id": self.node_id,
            "display_name": display_name,
            "form_id": form_id,
            "endpoints": endpoints or [],
        }
        if role_title:
            payload["role_title"] = role_title
        if visual_preset:
            payload["visual_preset"] = visual_preset
        if isinstance(persona_meta, dict) and persona_meta:
            payload["persona_meta"] = persona_meta
        return self._request(
            "POST",
            "/rendezvous/register",
            payload,
            timeout=timeout,
        )

    def pair_create(
        self,
        *,
        code: str | None = None,
        code_format: str = "6digit",
        ttl_seconds: int = 300,
        display_name: str = "",
        form_id: str = "knight",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        endpoints: list[dict[str, Any]] | None = None,
        x25519_priv: Any = None,
        offer_expires_at: int | None = None,
        timeout: float = 10.0,
    ) -> tuple[Any, dict[str, Any]]:
        """Create a pairing room with a signed ephemeral X25519 offer bound to the room code."""
        attempts = 1 if code else 5
        last_err: Exception | None = None
        for _ in range(attempts):
            candidate = e2ee.normalize_room_code(code) if code else e2ee.generate_room_code(code_format)
            offer_exp = (
                int(offer_expires_at)
                if offer_expires_at is not None
                else int(time.time()) + max(15, min(int(ttl_seconds), 300))
            )
            x_priv, offer = e2ee.create_signed_key_offer(
                self._priv,
                node_id=self.node_id,
                room_code=candidate,
                expires_at=offer_exp,
                x25519_priv=x25519_priv,
            )
            body: dict[str, Any] = {
                "code": candidate,
                "code_format": code_format,
                "ttl_seconds": ttl_seconds,
                "display_name": display_name,
                "form": form_id,
                "endpoints": endpoints or [],
                "offer": offer,
            }
            if role_title:
                body["role_title"] = role_title
            if visual_preset:
                body["visual_preset"] = visual_preset
            if isinstance(persona_meta, dict) and persona_meta:
                body["persona_meta"] = persona_meta
            try:
                res = self._request(
                    "POST",
                    "/rendezvous/pair/create",
                    body,
                    timeout=timeout,
                )
                return x_priv, res
            except RendezvousHTTPError as exc:
                last_err = exc
                if exc.status == 409 and not code:
                    continue
                raise
        assert last_err is not None
        raise last_err

    def pair_join(
        self,
        *,
        code: str,
        display_name: str = "",
        form_id: str = "traveler",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        endpoints: list[dict[str, Any]] | None = None,
        ttl_seconds: int = 300,
        timeout: float = 10.0,
    ) -> tuple[Any, dict[str, Any]]:
        """Join a pairing room, verify creator's signed X25519 offer, and independently compute SAS."""
        norm_code = e2ee.normalize_room_code(code)
        offer_exp = int(time.time()) + max(15, min(int(ttl_seconds), 300))
        x_priv, offer = e2ee.create_signed_key_offer(
            self._priv,
            node_id=self.node_id,
            room_code=norm_code,
            expires_at=offer_exp,
        )
        body: dict[str, Any] = {
            "code": norm_code,
            "display_name": display_name,
            "form": form_id,
            "endpoints": endpoints or [],
            "offer": offer,
        }
        if role_title:
            body["role_title"] = role_title
        if visual_preset:
            body["visual_preset"] = visual_preset
        if isinstance(persona_meta, dict) and persona_meta:
            body["persona_meta"] = persona_meta
        res = self._request(
            "POST",
            "/rendezvous/pair/join",
            body,
            timeout=timeout,
        )
        peer = res.get("peer") or res.get("creator")
        if not isinstance(peer, dict):
            raise e2ee.SignatureError("Rendezvous response missing creator key offer")
        verified = e2ee.verify_signed_key_offer(
            {
                "node_id": peer.get("node_id"),
                "room_code": norm_code,
                "ed25519_pub": peer.get("ed25519_pub"),
                "x25519_pub": peer.get("x25519_pub"),
                "expires_at": peer.get("offer_expires_at"),
                "signature": peer.get("offer_signature"),
            },
            expected_room_code=norm_code,
        )
        local_sas = e2ee.compute_sas_fingerprint(
            self.ed25519_pub,
            verified["ed25519_pub"],
            offer["x25519_pub"],
            verified["x25519_pub"],
        )
        res["sas_fingerprint"] = local_sas
        return x_priv, res

    def pair_status(self, code: str, *, use_query_auth: bool = False, timeout: float = 10.0) -> dict[str, Any]:
        norm_code = e2ee.normalize_room_code(code)
        qs = parse.urlencode({"code": norm_code})
        return self._request(
            "GET",
            "/rendezvous/pair/status",
            query=qs,
            timeout=timeout,
            use_query_auth=use_query_auth,
        )

    def pair_confirm(
        self,
        code: str,
        *,
        sas_fingerprint: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        norm_code = e2ee.normalize_room_code(code)
        payload: dict[str, Any] = {"code": norm_code}
        if sas_fingerprint:
            payload["sas_fingerprint"] = sas_fingerprint
        return self._request("POST", "/rendezvous/pair/confirm", payload, timeout=timeout)

    def resolve(
        self,
        target_node_id: str,
        *,
        expected_ed25519_pub: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"target_node_id": target_node_id.strip().lower()}
        if expected_ed25519_pub:
            payload["expected_ed25519_pub"] = expected_ed25519_pub.strip().lower()
        return self._request("POST", "/rendezvous/resolve", payload, timeout=timeout)

    def relay_send(
        self,
        to_node_id: str,
        envelope: dict[str, Any],
        *,
        ttl_seconds: int = 3600,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/relay/send",
            {"to_node_id": to_node_id.strip().lower(), "envelope": envelope, "ttl_seconds": ttl_seconds},
            timeout=timeout,
        )

    def relay_poll(self, *, wait: float = 10.0, max_items: int = 16) -> dict[str, Any]:
        wait_s = max(0.0, min(float(wait), 25.0))
        return self._request(
            "POST",
            "/relay/poll",
            {"wait": wait_s, "max_items": max(1, min(int(max_items), 64))},
            timeout=wait_s + 10.0,
        )


class RendezvousWorker:
    """Outbound-only worker maintaining Rendezvous registration, blind E2EE poll & edge-runtime.json."""

    def __init__(
        self,
        *,
        rendezvous_url: str,
        node_id: str,
        state: str | Path,
        display_name: str = "",
        form_id: str = "knight",
        role_title: str = "",
        visual_preset: str = "",
        persona_meta: dict[str, Any] | None = None,
        poll_wait: float = 10.0,
        upgrade_probe_interval: float = 60.0,
        message_handler: Callable[[str, bytes, dict[str, Any]], None] | None = None,
        endpoints_provider: Callable[[], list[dict[str, Any]]] | None = None,
        ca_file: str | Path | None = None,
    ) -> None:
        self.state = Path(state)
        self.rendezvous_url = validate_rendezvous_url(rendezvous_url)
        self.node_id = node_id.strip().lower()
        self.display_name = display_name or self.node_id
        self.form_id = form_id
        self.role_title = str(role_title or "").strip()
        self.visual_preset = str(visual_preset or "").strip()
        self.persona_meta = dict(persona_meta) if isinstance(persona_meta, dict) else {}
        self.poll_wait = max(0.05, min(float(poll_wait), 25.0))
        self.upgrade_probe_interval = max(1.0, float(upgrade_probe_interval))
        self.message_handler = message_handler
        self.endpoints_provider = endpoints_provider
        self.client = RendezvousClient(
            rendezvous_url=self.rendezvous_url,
            node_id=self.node_id,
            state_dir=self.state,
            ca_file=ca_file,
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.connected = False
        self.last_poll_at: str | None = None
        self.last_error: str | None = None
        self._last_endpoints_sig: str = ""
        self._last_probe_monotonic: float = 0.0

    def _current_endpoints(self) -> list[dict[str, Any]]:
        if self.endpoints_provider is not None:
            return self.endpoints_provider()
        from .node_federation import enumerate_candidate_endpoints
        return enumerate_candidate_endpoints()

    def _persist_runtime(self) -> None:
        with self._lock:
            connected = self.connected
            last_poll = self.last_poll_at
        write_edge_runtime_status(
            self.state,
            connected=connected,
            transport="e2ee_relay",
            rendezvous_url=self.rendezvous_url,
            edge_url=self.rendezvous_url,
            node_id=self.node_id,
            mode="e2ee-rendezvous",
            last_poll_at=last_poll,
        )

    def refresh_registration_if_changed(self, *, force: bool = False) -> bool:
        eps = self._current_endpoints()
        sig = json.dumps(eps, sort_keys=True, separators=(",", ":"))
        if not force and sig == self._last_endpoints_sig:
            return False
        self.client.register(
            display_name=self.display_name,
            form_id=self.form_id,
            role_title=self.role_title,
            visual_preset=self.visual_preset,
            persona_meta=self.persona_meta,
            endpoints=eps,
        )
        self._last_endpoints_sig = sig
        return True

    def poll_once(self, *, wait: float | None = None, max_items: int = 16) -> int:
        self.refresh_registration_if_changed(force=(not self._last_endpoints_sig))
        resp = self.client.relay_poll(wait=(self.poll_wait if wait is None else wait), max_items=max_items)
        with self._lock:
            self.connected = True
            self.last_poll_at = timestamp()
            self.last_error = None
        self._persist_runtime()

        messages = resp.get("messages") or []
        delivered = 0
        from . import peer_transport

        for item in messages:
            from_id = str(item.get("from_node_id") or "").strip().lower()
            from_pub = str(item.get("from_ed25519_pub") or "").strip().lower() or None
            env = item.get("envelope")
            if not from_id or not isinstance(env, dict):
                continue
            try:
                plaintext, _ = peer_transport.decrypt_from_peer(
                    self.state,
                    from_id,
                    env,
                    expected_ed25519_pub=from_pub,
                )
            except (Fault, e2ee.E2EEError):
                continue
            delivered += 1
            if self.message_handler is not None:
                try:
                    self.message_handler(from_id, plaintext, env)
                except Exception:
                    pass
        return delivered

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def set_message_handler(
        self,
        handler: Callable[[str, bytes, dict[str, Any]], None] | None,
    ) -> None:
        self.message_handler = handler

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name=f"rendezvous-worker-{self.node_id}", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        with self._lock:
            self.connected = False
        self._persist_runtime()

    def _run_loop(self) -> None:
        backoff = 0.5
        while not self._stop.is_set():
            try:
                self.poll_once(wait=self.poll_wait)
                backoff = 0.5
                now_mono = time.monotonic()
                if now_mono - self._last_probe_monotonic >= self.upgrade_probe_interval:
                    self._last_probe_monotonic = now_mono
                    try:
                        from .node_federation import NodeFederationStore, probe_and_upgrade_peers

                        fed = NodeFederationStore(self.state / "central.sqlite", state_dir=self.state)
                        probe_and_upgrade_peers(fed, rendezvous_client=self.client)
                    except Exception:
                        pass
            except Exception as exc:
                with self._lock:
                    self.connected = False
                    self.last_error = _scrub_error(f"{type(exc).__name__}: {exc}")
                self._persist_runtime()
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 10.0)


def _load_edge_config(state: Path | None) -> dict | None:
    if state is None:
        return None
    cfg_path = Path(state) / "edge.json"
    if not cfg_path.is_file() or cfg_path.is_symlink():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def edge_status(state=None) -> dict:
    """Return privacy-safe zero-inbound-port Edge / Rendezvous status for `/api/edge/status`."""
    state_path = Path(state) if state is not None else None
    legacy_cfg = _load_edge_config(state_path)
    modern_cfg = read_edge_config(state_path) if state_path is not None else {}

    with _RUNTIME_LOCK:
        active_list = [client.snapshot() for client in _ACTIVE_CLIENTS.values()]
    connected_tunnels = [item for item in active_list if item["connected"]]

    if active_list:
        primary = connected_tunnels[0] if connected_tunnels else active_list[0]
        return {
            "configured": True,
            "connected": bool(connected_tunnels),
            "edge_url": primary["edge_url"],
            "rendezvous_url": modern_cfg.get("rendezvous_url") or primary["edge_url"],
            "transport": "edge-outbound",
            "mode": "edge-outbound",
            "inbound_ports": 0,
            "active_tunnels": len(connected_tunnels),
            "node_id": primary["node_id"],
            "allowed_tools": primary["allowed_tools"],
            "last_poll_at": primary["last_poll_at"],
            "pid": os.getpid(),
            "note": (
                "已启用纯出站云边缘隧道：本机零公网入站端口，远端 OAuth 2.1 MCP 与 Webhook 经由本地策略白名单安全转发。"
                if connected_tunnels
                else "已配置纯出站云边缘隧道，等待重新连接远端 Edge Relay（本机保持零公网入站端口）。"
            ),
        }

    # Cross-process runtime fallback via atomic `<state>/edge-runtime.json`.
    runtime = read_edge_runtime_status(state_path)
    if runtime is not None and runtime["live"]:
        rt_url = runtime["edge_url"] or runtime["rendezvous_url"] or modern_cfg.get("rendezvous_url") or None
        rv_url = runtime["rendezvous_url"] or modern_cfg.get("rendezvous_url") or rt_url
        is_conn = bool(runtime["connected"])
        allowed_list = runtime["allowed_tools"] or sorted(DEFAULT_READ_TOOLS)
        return {
            "configured": True,
            "connected": is_conn,
            "edge_url": rt_url,
            "rendezvous_url": rv_url,
            "transport": runtime["transport"] or "e2ee_relay",
            "mode": runtime["mode"] or "e2ee-rendezvous",
            "inbound_ports": 0,
            "active_tunnels": 1 if is_conn else 0,
            "node_id": runtime["node_id"],
            "allowed_tools": allowed_list,
            "last_poll_at": runtime["last_poll_at"],
            "updated_at": runtime["updated_at"],
            "pid": runtime["pid"],
            "note": (
                "已检测到活跃的跨进程出站 Edge / Rendezvous 客户端（零公网入站端口）。"
                if is_conn
                else "已检测到出站 Edge / Rendezvous 进程，正在重连远端中继（零公网入站端口）。"
            ),
        }

    if legacy_cfg and legacy_cfg.get("edge_url"):
        safe_url = mask_edge_url(str(legacy_cfg.get("edge_url")))
        allowed = legacy_cfg.get("allowed_tools")
        allowed_list = sorted(str(t) for t in allowed) if isinstance(allowed, list) else sorted(DEFAULT_READ_TOOLS)
        return {
            "configured": True,
            "connected": False,
            "edge_url": safe_url,
            "rendezvous_url": modern_cfg.get("rendezvous_url") or None,
            "transport": "",
            "mode": "edge-outbound",
            "inbound_ports": 0,
            "active_tunnels": 0,
            "node_id": str(legacy_cfg.get("node_id") or "local-avalon"),
            "allowed_tools": allowed_list,
            "last_poll_at": runtime["last_poll_at"] if runtime else None,
            "note": "已检测到 .relay/edge.json 纯出站配置，当前未启动后台隧道客户端；本机保持零公网入站端口。",
        }

    if modern_cfg.get("rendezvous_url") or modern_cfg.get("relay_url"):
        rv_url = modern_cfg.get("rendezvous_url") or modern_cfg.get("relay_url")
        return {
            "configured": True,
            "connected": False,
            "edge_url": modern_cfg.get("relay_url") or rv_url,
            "rendezvous_url": rv_url,
            "transport": "e2ee_relay" if modern_cfg.get("enabled") else "",
            "mode": "e2ee-rendezvous",
            "inbound_ports": 0,
            "active_tunnels": 0,
            "node_id": runtime["node_id"] if runtime else None,
            "allowed_tools": sorted(DEFAULT_READ_TOOLS),
            "last_poll_at": runtime["last_poll_at"] if runtime else None,
            "note": "已配置 Rendezvous / E2EE 盲中继地址，支持 6 位配对码直连与纯出站加密中继。",
        }

    return {
        "configured": False,
        "connected": False,
        "edge_url": None,
        "rendezvous_url": None,
        "transport": "",
        "mode": "local-only",
        "inbound_ports": 0,
        "active_tunnels": 0,
        "node_id": None,
        "allowed_tools": sorted(DEFAULT_READ_TOOLS),
        "last_poll_at": None,
        "note": "纯本地安全模式（零公网入站端口）。如需接入 Meta Muse 或跨网 E2EE 配对，可自托管 desk.edge_relay 并通过纯出站连接。",
    }


def handle(server, actor, method, path, data, query="") -> dict:
    """Optional HTTP router helper for `/api/edge/status`."""
    if getattr(server, "worker_only", False) or actor != server.store.owner_id:
        raise Fault(403, "云边缘状态仅限本机机主查看")
    if method == "GET" and path == "/api/edge/status":
        return edge_status(getattr(server, "state", None))
    raise Fault(404, "找不到云边缘接口")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Avalon zero-inbound-port outbound Edge & Rendezvous Client")
    parser.add_argument("--edge-url", default="")
    parser.add_argument("--rendezvous-url", default="")
    parser.add_argument("--edge-config", type=Path, default=None)
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    parser.add_argument("--node-id", default=os.environ.get("AVALON_EDGE_NODE_ID", "local-avalon"))
    parser.add_argument("--secret-env", default="AVALON_EDGE_SECRET")
    parser.add_argument("--local-mcp-url", default=DEFAULT_LOCAL_MCP_URL)
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--allow-tools", default=",".join(sorted(DEFAULT_READ_TOOLS)))
    parser.add_argument("--poll-wait", type=float, default=15.0)
    args = parser.parse_args(argv)

    # Resolve Rendezvous URL from flag or config file when running in Rendezvous/E2EE mode.
    rv_url = str(args.rendezvous_url or "").strip()
    edge_url = str(args.edge_url or "").strip()
    if args.edge_config and args.edge_config.is_file():
        cfg_data = json.loads(args.edge_config.read_text(encoding="utf-8-sig"))
        if isinstance(cfg_data, dict):
            rv_url = rv_url or str(cfg_data.get("rendezvous_url") or cfg_data.get("relay_url") or "").strip()
            edge_url = edge_url or str(cfg_data.get("edge_url") or "").strip()
    elif not edge_url and not rv_url:
        cfg_data = read_edge_config(args.state)
        rv_url = str(cfg_data.get("rendezvous_url") or cfg_data.get("relay_url") or "").strip()

    if rv_url and not edge_url:
        from types import SimpleNamespace
        from .node_federation import NodeFederationStore
        from .peer_transport import NodeTransport, handle_incoming_envelope

        fed_store = NodeFederationStore(args.state / "central.sqlite", state_dir=args.state)
        holder = SimpleNamespace(
            state=args.state,
            node_federation=fed_store,
            node_id=args.node_id,
            peer_server=None,
            allow_loopback_peers=False,
        )
        holder.node_transport = NodeTransport(holder)

        def _cli_handler(from_id: str, plaintext: bytes, env: dict[str, Any]) -> None:
            handle_incoming_envelope(
                holder,
                from_id,
                plaintext,
                env,
                source_transport="e2ee_relay",
                allow_inline_reply=False,
            )

        worker = RendezvousWorker(
            rendezvous_url=rv_url,
            node_id=args.node_id,
            state=args.state,
            poll_wait=args.poll_wait,
            message_handler=_cli_handler,
        )
        worker.start()
        print(f"Avalon Rendezvous E2EE Worker active (node={args.node_id}, inbound_ports=0)", flush=True)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            worker.stop()
        return 0

    if not edge_url:
        raise SystemExit("Provide --edge-url (HMAC mode) or --rendezvous-url / --edge-config (Rendezvous E2EE mode)")

    secret = os.environ.get(args.secret_env, "").strip()
    if not secret:
        raise SystemExit(f"Set {args.secret_env} before starting edge client")
    actor_token = args.token_file.read_text(encoding="utf-8").strip() if args.token_file else os.environ.get("RELAYDESK_ACTOR_TOKEN")
    tools = {t.strip() for t in args.allow_tools.split(",") if t.strip()}
    client = EdgeClient(
        edge_url=edge_url,
        node_id=args.node_id,
        node_secret=secret,
        local_mcp_url=args.local_mcp_url,
        local_actor_token=actor_token,
        allowed_tools=tools,
        state=args.state,
        poll_wait=args.poll_wait,
    )
    client.start()
    print(f"Avalon Outbound Edge Client active (node={args.node_id}, inbound_ports=0)", flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        client.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
