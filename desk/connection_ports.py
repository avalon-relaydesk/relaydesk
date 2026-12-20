"""Owner-only connection directory. Only an explicit check may do local I/O over HTTP."""

import http.client
import ipaddress
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from . import gateway_bridge
from .store import Fault


_SERVICES = {
    "workspace": "avalon-relaydesk",
    "model": "avalon-model-gateway",
    "mcp": "avalon-mcp-http",
    "saber": "saber-native-lite",
    "peer": "avalon-peer-endpoint",
}
_HEALTH_LIMIT = 4096
_TIMEOUT = 0.65


def _check(host, port, expected):
    """Use a direct numeric loopback connection, without proxies, cookies or redirects."""
    if not ipaddress.ip_address(host).is_loopback:
        return "non_loopback"
    conn = http.client.HTTPConnection(host, port, timeout=_TIMEOUT)
    try:
        sidecar = expected == _SERVICES["saber"]
        peer = expected == _SERVICES["peer"]
        conn.request("GET", "/health" if sidecar else "/peer/healthz" if peer else "/healthz",
                     headers={"Accept": "application/json", "Connection": "close"})
        with conn.getresponse() as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                return "mismatch"
            body = response.read(_HEALTH_LIMIT + 1)
            if len(body) > _HEALTH_LIMIT:
                return "mismatch"
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict) or payload.get("ok") is not True:
                return "mismatch"
            if sidecar:
                return "verified" if payload.get("engine") == "native-lite" and payload.get("ready") is True else "mismatch"
            if peer and (payload.get("peer_port") != port or payload.get("version") != 1):
                return "mismatch"
            return "verified" if payload.get("service") == expected else "mismatch"
    except (OSError, http.client.HTTPException):
        return "unreachable"
    except (ValueError, RecursionError):
        return "mismatch"
    finally:
        conn.close()


def _local_address(kind, host, port, source, check, *, configured=True):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid configured port")
    host = gateway_bridge._validate_host(host, allow_private_network=True)
    if "%" in host:
        raise ValueError("Scoped address")
    if host.lower() == "localhost":
        host = "127.0.0.1"
    address = ipaddress.ip_address(gateway_bridge._client_host(host))
    base = gateway_bridge.endpoints_for(str(address), port)["anthropic"]
    path = {"workspace": "/", "model": "/v1", "mcp": "/mcp", "saber": "/health"}[kind]
    if not configured:
        status = "candidate"
    elif not address.is_loopback:
        status = "non_loopback"
    elif check:
        status = _check(str(address), port, _SERVICES[kind])
    else:
        status = "unchecked"
    return {"url": base + path, "source": source, "status": status}


def _workspace(server, check):
    # MobileRelay serves a configured HTTPS origin. Never infer its public URL
    # from a request header, or treat its TLS port as the local HTTP relay.
    authority = getattr(server, "authority", "")
    if authority:
        if not re.fullmatch(r"[a-zA-Z0-9.\[\]:-]+", authority):
            raise ValueError("Invalid HTTPS authority")
        origin = urlsplit("https://" + authority)
        if not origin.hostname or origin.port == 0 or authority.endswith(":"):
            raise ValueError("Invalid HTTPS origin")
        return {"url": origin.geturl() + "/", "source": "https_origin", "status": "https"}
    address = getattr(server, "server_address", None)
    host = address[0] if address else getattr(server, "_bind_host", "127.0.0.1")
    port = address[1] if address else getattr(server, "server_port", None)
    return _local_address("workspace", host, port, "relay", check)


def _model(server, check):
    # The bridge resolves a managed listener ahead of a pending settings change.
    # Never serialize its credential, configuration, or raw parsing errors.
    host, port, _, configured = gateway_bridge.gateway_settings_full(server.state, server=server)
    managed, _, _, _ = gateway_bridge._managed_info(server.state)
    supervised = getattr(server, "model_gateway_port", None) is not None
    source = ("managed" if managed else "gateway_service" if supervised
              else "gateway" if configured else "gateway_unconfigured")
    return _local_address("model", host, port, source, check, configured=managed or supervised or configured)


def _saber(server, check):
    return _local_address("saber", "127.0.0.1", server.saber_port, "saber_service", check)


def _mcp(server, check):
    # desk.service knows its own HTTP MCP port. Standalone relays do not know
    # whether a separate MCP process exists, so a default is only a suggestion.
    port = getattr(server, "mcp_http_port", getattr(server, "mcp_port", None))
    if port is None:
        source = "mcp_disabled" if hasattr(server, "mcp_http_port") else "mcp_default"
        return _local_address("mcp", "127.0.0.1", gateway_bridge.DEFAULT_MCP_PORT, source, check, configured=False)
    return _local_address("mcp", "127.0.0.1", port, "mcp_service", check)


def agent_request(server, path, data, query):
    """Supply supervised endpoints to both adapter preview and sync.

    Explicit per-client overrides win. A standalone relay leaves the adapter's
    model route alone. The UI can bind a write to its previewed MCP address.
    """
    listing = path == "/api/agents"
    if not listing and (path != "/api/agents/sync" or not isinstance(data, dict)):
        return data, query
    params = parse_qs(query) if listing else data
    defaults = {}
    if not listing and "dry_run" in data and not isinstance(data["dry_run"], bool):
        raise Fault(400, "dry_run 必须是布尔值")
    if not listing and "expected_mcp_url" in data:
        if "mcp_url" in data or data["expected_mcp_url"] != _mcp(server, False)["url"]:
            raise Fault(409, "MCP 接入地址已变化，请重新预览再同步")
        data = {k: v for k, v in data.items() if k != "expected_mcp_url"}
    if "mcp_url" not in params:
        defaults["mcp_url"] = _mcp(server, False)["url"]
    if getattr(server, "model_gateway_port", None) is not None or getattr(server, "model_gateway_host", None):
        host, port, _, _ = gateway_bridge.gateway_settings_full(server.state, server=server)
        if not params.get("gateway_host") and not params.get("host"):
            defaults["gateway_host"] = gateway_bridge._client_host(host)
        if params.get("gateway_port") is None and not (listing and params.get("port")):
            defaults["gateway_port"] = port
    if not defaults:
        return data, query
    if listing:
        return data, "&".join(filter(None, (query, urlencode(defaults))))
    return data | defaults, query


def agent_response(server, path, data, query, result):
    """Describe only relay-generated addresses. Never reflect caller-supplied URLs."""
    if path == "/api/agents":
        provided = "mcp_url" in parse_qs(query)
    elif path == "/api/agents/sync" and isinstance(data, dict):
        provided = "mcp_url" in data or data.get("mode") == "gateway"
    else:
        return result
    if provided or not isinstance(result, dict):
        return result
    return result | {"mcp_connection": _mcp(server, False)}


def handle(server, actor, method, path, data):
    server.store.check_access(actor)
    if server.worker_only or not actor or actor != server.store.owner_id:
        raise Fault(403, "仅机主可查看本机接入地址")
    if path not in ("/api/connections", "/api/connections/check"):
        raise Fault(404, "没有此接入地址接口")
    check = path == "/api/connections/check"
    if method != ("POST" if check else "GET"):
        raise Fault(405, "请求方法不受支持")
    if data is not None and (not isinstance(data, dict) or data):
        raise Fault(400, "接入地址由本机配置决定，不接受额外参数")

    rows = []
    entries = [("workspace", _workspace), ("model", _model), ("mcp", _mcp)]
    if not getattr(server, "authority", "") and getattr(server, "saber_port", None) is not None:
        entries.append(("saber", _saber))
    for name, resolve in entries:
        try:
            item = resolve(server, check)
        except (Fault, ValueError, TypeError, OSError, RecursionError):
            item = {"url": None, "source": "invalid", "status": "invalid"}
        rows.append({"id": name, **item})
    return {"connections": rows}
