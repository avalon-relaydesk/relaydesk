"""Owner-authenticated Web/Mobile control-plane bridge to the local model gateway.

Never exposes provider API keys, RELAYDESK_MODEL_KEY, or private local paths to browser clients
(except explicit one-time secret creation responses for initial setup or newly issued multi-keys).
Provides graceful HTTP 200 structured fallbacks when the local model gateway is offline.
"""
from __future__ import annotations

import atexit
from contextlib import closing, nullcontext
from dataclasses import dataclass
from http.client import HTTPException
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time
from urllib import error, parse, request

from . import extensions, gateway_profiles, handoff_mcp, model_config, model_presets
from .fs_compat import (
    ProcessJobObject,
    atomic_write_text,
    default_python_executable,
    ensure_private_dir,
    ensure_private_file_permissions,
    terminate_process_tree,
    windows_creationflags,
)
from .model_gateway import (
    ALLOWED_TOP_KEYS,
    ENV,
    MODELS,
    POOL_FIELDS,
    SUPPORTED_PROTOCOLS,
    SUPPORTS_HOST_FLAG,
    UPSTREAM_FIELDS,
    is_private_or_loopback_host,
    unescape_env_double_quoted,
)
from .model_plugins import FORBIDDEN_INJECT_HEADERS
from .model_router import STAYS_MODES, STRATEGIES, validate_routing_rule
from .secret_patterns import COMBINED_SECRET_RE, redact_secrets
from .store import Fault


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8771
DEFAULT_MCP_PORT = 8775
DEFAULT_MODEL = "smart-pool"
DEFAULT_INIT_ALIAS = "default-chat"
MAX_GATEWAY_BODY = 2 * 1024 * 1024
VALID_COMPAT_MODES = frozenset({"lenient", "strict"})
VALID_PRIVACY_MODES = frozenset({"off", "block", "redact", "mask"})
VALID_PRIVACY_L2_BACKENDS = frozenset({"", "none", "off", "onnx", "ollama", "pf_serve"})
ALLOWED_HF_HOSTS = frozenset({"huggingface.co", "hf-mirror.com"})
_SECRET_ENV_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
_SECRET_ENV_NAMES = frozenset({"RELAYDESK_MODEL_KEY", "API_KEY", "TOKEN", "SECRET", "PASSWORD"})
_FORBIDDEN_SECRET_ENV_PREFIXES: tuple[str, ...] = (
    "PYTHON",
    "LD_",
    "DYLD_",
    "SSL_",
    "AVALON_STATE",
    "AVALON_HF_",
    "AVALON_SUPERVISED",
    "AVALON_LAUNCHD",
    "AVALON_BRAND",
    "AVALON_PEER",
    "AVALON_SABER",
    "AVALON_NODE",
    "AVALON_COOKIE_",
    "AVALON_DISABLE_",
    "RELAYDESK_STATE",
    "RELAYDESK_PORT",
    "RELAYDESK_MODEL_HOST",
    "RELAYDESK_MODEL_PORT",
    "BASH_FUNC_",
    "GLIBC_",
    "GCONV_",
    "PERL5",
    "JAVA_TOOL_OPTIONS",
    "JDK_JAVA_OPTIONS",
)
_FORBIDDEN_SECRET_ENV_NAMES: frozenset[str] = frozenset({
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "SHELL",
    "ENV",
    "BASH_ENV",
    "ZDOTDIR",
    "IFS",
    "CDPATH",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "FTP_PROXY",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "SSLKEYLOGFILE",
    "NODE_OPTIONS",
    "NODE_EXTRA_CA_CERTS",
    "NODE_PATH",
    "RUBYOPT",
    "HF_ENDPOINT",
    "HF_HOME",
    "HUGGINGFACE_HUB_CACHE",
    "HF_HUB_CACHE",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
})


def _is_safe_secret_env_name(name: str, *, allow_master_key: bool = False) -> bool:
    if not isinstance(name, str) or not ENV.fullmatch(name):
        return False
    upper = name.upper()
    if upper == "RELAYDESK_MODEL_KEY":
        return bool(allow_master_key)
    if upper in _FORBIDDEN_SECRET_ENV_NAMES:
        return False
    if any(upper.startswith(prefix) for prefix in _FORBIDDEN_SECRET_ENV_PREFIXES):
        return False
    return True


def _validate_safe_secret_env_name(
    name: str,
    *,
    allow_master_key: bool = False,
    context: str = "环境变量",
) -> str:
    if not isinstance(name, str) or not ENV.fullmatch(name):
        raise Fault(400, f"无效的{context}名：{name}")
    if not _is_safe_secret_env_name(name, allow_master_key=allow_master_key):
        raise Fault(400, f"禁止通过控制面配置受保护或危险的系统{context}：{name}")
    return name


def _safe_urlsplit(raw_url: str, *, error_msg: str):
    try:
        parsed = parse.urlsplit(raw_url)
        _ = parsed.port
    except ValueError:
        raise Fault(400, error_msg) from None
    return parsed

KEY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
PRIVACY_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,80}$")
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,63}$")
ALIAS_PATTERN_RE = re.compile(r"^[a-zA-Z0-9*?_.:/-]{1,160}$")
SAFE_ENV_SEGMENT_RE = re.compile(r"[^A-Z0-9]+")

DEFAULT_USAGE_SUMMARY = {
    "total_requests": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "cached_tokens": 0,
    "estimated_cost_usd": 0.0,
    "avg_ttft_ms": 0.0,
    "avg_tps": 0.0,
}

SENSITIVE_KEYS = frozenset({
    "key",
    "api_key",
    "secret",
    "app_secret",
    "token",
    "access_token",
    "refresh_token",
    "authorization",
    "x-api-key",
    "x-goog-api-key",
    "password",
    "private_key",
    "relaydesk_model_key",
    "sha256",
})

_SHORT_CREDENTIALS = re.compile(
    r"(?i)(?:Bearer\s+[A-Za-z0-9_.-]{8,}|(?<![A-Za-z0-9])(?:sk|avk|avm)-[A-Za-z0-9_-]{12,}"
    r"|(?:avk|avm)_[A-Za-z0-9_-]{12,}"
    r"|-----BEGIN [A-Z ]*(?:PRIVATE KEY|CERTIFICATE)-----[\s\S]*)"
)
SECRET_PATTERNS = re.compile(COMBINED_SECRET_RE.pattern + "|(?i:" + _SHORT_CREDENTIALS.pattern.removeprefix("(?i)") + ")")


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise _GatewayUnavailable("unexpected redirect from local model gateway")


class _GatewayUnavailable(Exception):
    pass


class _GatewayHTTPError(Exception):
    def __init__(self, status, message, body="", headers=None):
        super().__init__(message)
        self.status = status
        self.body = body
        self.headers = headers or {}


@dataclass
class _ManagedGateway:
    proc: subprocess.Popen
    host: str
    port: int
    config_path: Path
    log_handle: object | None = None
    job_object: ProcessJobObject | None = None


_MANAGED_LOCK = threading.Lock()
_MANAGED_PROCS: dict[str, _ManagedGateway] = {}

_PRIVACY_LOCK = threading.Lock()
_PRIVACY_MANAGERS: dict[str, object] = {}


def _state_key(state) -> str:
    return str(Path(state).expanduser().resolve())


def _profile_dir(state) -> Path:
    return Path(state) / "model-profiles"


def _config_path(state) -> Path:
    return _profile_dir(state) / "gateway.json"


def _secrets_path(state) -> Path:
    return _profile_dir(state) / "secrets.env"


def _legacy_env_path(state) -> Path:
    return _profile_dir(state) / "gateway.env"


def _keys_path(state) -> Path:
    return _profile_dir(state) / "keys.json"


def _client_host(host: str | None) -> str:
    raw = str(host or DEFAULT_HOST).strip()
    if raw in {"", "0.0.0.0"}:
        return "127.0.0.1"
    if raw == "::":
        return "::1"
    return raw


def _format_url_host(host: str | None) -> str:
    h = _client_host(host)
    if ":" in h and not h.startswith("["):
        return f"[{h}]"
    return h


def endpoints_for(host: str | None, port: int) -> dict[str, str]:
    base = f"http://{_format_url_host(host)}:{int(port)}"
    return {
        "openai": f"{base}/v1",
        "anthropic": base,
        "gemini": f"{base}/v1beta",
    }


def _mask_secret_hint(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) < 12:
        return "••••"
    return f"{cleaned[:3]}••••{cleaned[-3:]}"


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _validate_host(host, *, allow_private_network: bool = False) -> str:
    if host is None:
        return DEFAULT_HOST
    if not isinstance(host, str):
        raise Fault(400, "host 须为字符串")
    cleaned = host.strip()
    if not cleaned:
        return DEFAULT_HOST
    if len(cleaned) > 128 or any(ch in cleaned for ch in (" ", "\t", "\r", "\n", "/", "\\", "\x00")):
        raise Fault(400, "host 格式无效")
    if _is_loopback_host(cleaned):
        return cleaned
    if not allow_private_network:
        raise Fault(400, "未开启允许私网访问开关时，仅允许绑定回环地址 127.0.0.1 / localhost / ::1")
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        raise Fault(400, "允许私网访问时，host 须为合法的回环、私网或 0.0.0.0/:: IP 地址") from None
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    allowed = (
        ip.is_unspecified
        or ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or (isinstance(ip, ipaddress.IPv4Address) and ip in cgnat)
    )
    if not allowed:
        raise Fault(400, "拒绝绑定公网可路由 IP 地址，仅允许回环或私网接口")
    return cleaned


def _validate_allowed_origins(raw) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise Fault(400, "allowed_origins 须为字符串数组")
    if len(raw) > 32:
        raise Fault(400, "allowed_origins 最多配置 32 条")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise Fault(400, "allowed_origins 元素须为字符串")
        origin = item.strip()
        if not origin:
            continue
        if "*" in origin or any(ord(c) <= 32 for c in origin):
            raise Fault(400, "allowed_origins 不允许使用通配符 * 或控制字符")
        parsed = _safe_urlsplit(
            origin,
            error_msg=f"无效的 Origin 白名单项（仅支持显式 http/https 源）：{origin}",
        )
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise Fault(400, f"无效的 Origin 白名单项（仅支持显式 http/https 源）：{origin}")
        canonical = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        if canonical not in out:
            out.append(canonical)
    return out


def _validate_compat_mode(raw) -> str:
    if raw is None:
        return "lenient"
    if not isinstance(raw, str) or raw.strip().lower() not in VALID_COMPAT_MODES:
        raise Fault(400, "protocol_compat_mode 仅支持 lenient 或 strict")
    return raw.strip().lower()


def fallback_payload(port=DEFAULT_PORT, configured=False, *, host=DEFAULT_HOST, managed_running=False):
    """Structured offline response so the frontend Gateway Console renders gracefully."""
    return {
        "configured": bool(configured),
        "running": False,
        "managed_running": bool(managed_running),
        "host": str(host or DEFAULT_HOST),
        "port": int(port),
        "endpoints": endpoints_for(host, port),
        "routes": {},
        "failovers": 0,
        "plugins": [],
        "masking": {"mode": "off", "hits": 0},
        "usage_summary": dict(DEFAULT_USAGE_SUMMARY),
        "recent": [],
    }


def parse_env_file(path):
    """Read an optional local KEY=VALUE file (e.g. .relay/model-profiles/secrets.env or gateway.env)."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return {}
    return gateway_profiles.read_env(path)


def _write_secrets_env(path: Path, mapping: dict[str, str]) -> None:
    if os.path.lexists(path) and path.is_symlink():
        raise Fault(400, "拒绝向符号链接写入 secrets.env")
    atomic_write_text(path, _secrets_text(mapping), mode=0o600)


def _secrets_text(mapping: dict[str, str]) -> str:
    lines = ["# Avalon local model gateway secrets (0600, local-only)"]
    for k in sorted(mapping):
        v = mapping[k]
        if not isinstance(k, str) or not ENV.fullmatch(k):
            raise Fault(400, f"无效的环境变量名：{k}")
        if not isinstance(v, str):
            raise Fault(400, f"环境变量 {k} 的值须为字符串")
        if any(ch in v for ch in ("\r", "\n", "\x00")):
            raise Fault(400, f"环境变量 {k} 包含非法换行或空字符")
        escaped = v.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{k}="{escaped}"')
    return "\n".join(lines) + "\n"


def _read_gateway_json(state) -> dict | None:
    cfg_path = _config_path(state)
    if cfg_path.is_symlink() or not cfg_path.is_file():
        return None
    try:
        if cfg_path.stat().st_size > MAX_GATEWAY_BODY:
            return None
        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def _parse_port(value, default=DEFAULT_PORT):
    if value is None or isinstance(value, bool):
        return default
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return port if 1 <= port <= 65535 else default


def _managed_info(state) -> tuple[bool, int | None, str | None, int | None]:
    key = _state_key(state)
    with _MANAGED_LOCK:
        entry = _MANAGED_PROCS.get(key)
        if entry is None:
            return False, None, None, None
        if entry.proc.poll() is not None:
            _cleanup_managed_entry_locked(key)
            return False, None, None, None
        return True, entry.proc.pid, entry.host, entry.port


def _cleanup_managed_entry_locked(key: str) -> None:
    entry = _MANAGED_PROCS.pop(key, None)
    if entry is None:
        return
    if entry.log_handle is not None:
        try:
            entry.log_handle.close()
        except OSError:
            pass
    if entry.job_object is not None:
        try:
            entry.job_object.close()
        except Exception:
            pass


def gateway_settings_full(state, environ=None, server=None) -> tuple[str, int, str | None, bool]:
    """Resolve local gateway (host, port, master_key, configured)."""
    env = os.environ if environ is None else environ
    legacy_env = parse_env_file(_legacy_env_path(state))
    secrets_env = parse_env_file(_secrets_path(state))
    cfg = _read_gateway_json(state) or {}

    managed_alive, _, managed_host, managed_port = _managed_info(state)

    server_port = getattr(server, "model_gateway_port", None) if server is not None else None
    server_host = getattr(server, "model_gateway_host", None) if server is not None else None
    server_key = getattr(server, "model_gateway_key", None) if server is not None else None

    if managed_alive and managed_port is not None:
        port = _parse_port(managed_port, default=DEFAULT_PORT)
    elif server_port is not None:
        port = _parse_port(server_port, default=DEFAULT_PORT)
    else:
        raw_port = (
            env.get("RELAYDESK_MODEL_PORT")
            or cfg.get("port")
            or secrets_env.get("RELAYDESK_MODEL_PORT")
            or legacy_env.get("RELAYDESK_MODEL_PORT")
        )
        port = _parse_port(raw_port, default=DEFAULT_PORT)

    if managed_alive and managed_host:
        host = managed_host
    elif isinstance(server_host, str) and server_host.strip():
        host = server_host.strip()
    else:
        raw_host = (
            env.get("RELAYDESK_MODEL_HOST")
            or cfg.get("host")
            or secrets_env.get("RELAYDESK_MODEL_HOST")
            or legacy_env.get("RELAYDESK_MODEL_HOST")
            or DEFAULT_HOST
        )
        host = str(raw_host).strip() if isinstance(raw_host, str) and raw_host.strip() else DEFAULT_HOST

    # Gateway overlays the managed file on the process environment at startup
    # and on every reload. An inherited key can be stale after a rotation.
    managed_file = cfg.get("secrets_env", "secrets.env") in ("secrets.env", "./secrets.env")
    key = server_key if server_key is not None else (
        (secrets_env.get("RELAYDESK_MODEL_KEY") if managed_file else None)
        or env.get("RELAYDESK_MODEL_KEY")
        or secrets_env.get("RELAYDESK_MODEL_KEY")
        or legacy_env.get("RELAYDESK_MODEL_KEY")
    )
    if isinstance(key, str):
        key = key.strip() or None
    else:
        key = None
    return host, port, key, bool(key)


def gateway_settings(state, environ=None, server=None):
    """Resolve local loopback gateway port, bearer key, and configured status."""
    _, port, key, configured = gateway_settings_full(state, environ=environ, server=server)
    return port, key, configured


def default_route_alias(state, fallback: str = DEFAULT_MODEL) -> str:
    """Return the first configured route alias from gateway.json, or fallback."""
    cfg = _read_gateway_json(state)
    if isinstance(cfg, dict) and isinstance(cfg.get("models"), dict) and cfg["models"]:
        first = next(iter(cfg["models"].keys()))
        if isinstance(first, str) and MODELS.fullmatch(first):
            return first
    return fallback


def configured_aliases(state) -> list[str]:
    cfg = _read_gateway_json(state)
    if isinstance(cfg, dict) and isinstance(cfg.get("models"), dict):
        names = list(cfg["models"])
        if cfg.get("route_groups"):
            from .route_groups import validate

            try:
                names.extend(validate(cfg["route_groups"], cfg["models"]))
            except ValueError:
                pass  # Keep ordinary aliases available while a local profile is being repaired.
        return [k for k in names if isinstance(k, str) and MODELS.fullmatch(k)]
    return []


def sanitize_payload(value, secrets_to_mask=()):
    """Recursively strip sensitive dict fields and redact secret strings."""
    masks = [s for s in secrets_to_mask if isinstance(s, str) and len(s) >= 8]
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            if isinstance(k, str) and k.lower() in SENSITIVE_KEYS:
                continue
            name = sanitize_payload(k, masks) if isinstance(k, str) else k
            cleaned[name] = sanitize_payload(v, masks)
        return cleaned
    if isinstance(value, list):
        return [sanitize_payload(item, masks) for item in value]
    if isinstance(value, tuple):
        return [sanitize_payload(item, masks) for item in value]
    if isinstance(value, str):
        text = value
        for secret in masks:
            if secret in text:
                text = text.replace(secret, "[REDACTED]")
        return _SHORT_CREDENTIALS.sub("[REDACTED]", redact_secrets(text))
    return value


def _gateway_request_raw(port, key, method, path, payload=None, *, timeout=4.0, host=DEFAULT_HOST,
                         extra_headers=None, expect_sse=False):
    """Issue a direct loopback/local HTTP request to local model_gateway (no proxy, no Origin)."""
    url = f"http://{_format_url_host(host)}:{int(port)}{path}"
    headers = {
        "Accept": "application/json",
    }
    if key:
        headers["Authorization"] = "Bearer " + key
    if extra_headers:
        headers.update(extra_headers)
    body = None
    if method in {"POST", "PUT", "PATCH"}:
        body = json.dumps({} if payload is None else payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = request.Request(url, data=body, headers=headers, method=method)
    opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
    try:
        with closing(opener.open(req, timeout=timeout)) as resp:
            raw = resp.read(MAX_GATEWAY_BODY + 1)
            if len(raw) > MAX_GATEWAY_BODY:
                raise _GatewayUnavailable("gateway response too large")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            if expect_sse and resp.headers.get_content_type() == "text/event-stream":
                return resp.status, resp_headers, raw
            data = json.loads(raw.decode("utf-8")) if raw else {}
            return resp.status, resp_headers, data
    except error.HTTPError as exc:
        code = exc.code if 400 <= exc.code < 600 else 502
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            err_body = exc.read(4096).decode("utf-8", errors="replace")
        except OSError:
            err_body = ""
        exc.close()
        raise _GatewayHTTPError(code, f"HTTP {code}", body=err_body, headers=resp_headers) from None
    except (error.URLError, HTTPException, OSError, TimeoutError, ValueError) as exc:
        raise _GatewayUnavailable(type(exc).__name__) from None


def _gateway_request(port, key, method, path, payload=None, timeout=4.0, host=DEFAULT_HOST):
    _, _, data = _gateway_request_raw(port, key, method, path, payload=payload, timeout=timeout, host=host)
    return data


def _probe_healthz(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        status, _, data = _gateway_request_raw(port, None, "GET", "/healthz", timeout=timeout, host=host)
        return (
            status == 200
            and isinstance(data, dict)
            and bool(data.get("ok"))
            and data.get("service") == "avalon-model-gateway"
        )
    except (_GatewayUnavailable, _GatewayHTTPError):
        return False


def _normalize_usage_summary(raw):
    summary = dict(DEFAULT_USAGE_SUMMARY)
    if not isinstance(raw, dict):
        return summary
    for field in ("total_requests", "prompt_tokens", "completion_tokens", "cached_tokens"):
        val = raw.get(field)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            summary[field] = int(val)
    for field in ("estimated_cost_usd", "avg_ttft_ms", "avg_tps"):
        val = raw.get(field)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            summary[field] = float(val)
    return summary


def _extract_masking(data):
    masking = data.get("masking")
    if isinstance(masking, dict):
        mode = masking.get("mode", "off")
        hits = masking.get("hits", 0)
        return {
            "mode": str(mode) if isinstance(mode, str) else "off",
            "hits": int(hits) if isinstance(hits, (int, float)) and not isinstance(hits, bool) else 0,
        }
    plugins = data.get("plugins")
    if isinstance(plugins, list):
        for item in plugins:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or item.get("name") or "").lower()
            if kind == "privacy_guard":
                mode = item.get("mode", "off")
                hits = item.get("hits", item.get("masked", item.get("redacted", item.get("blocked", 0))))
                return {
                    "mode": str(mode) if isinstance(mode, str) else "off",
                    "hits": int(hits) if isinstance(hits, (int, float)) and not isinstance(hits, bool) else 0,
                }
    return {"mode": "off", "hits": 0}


# ---------------------------------------------------------------------------
# Subprocess lifecycle: init / start / stop
# ---------------------------------------------------------------------------

def _model_gateway_supports_host_flag() -> bool:
    """Return whether desk.model_gateway CLI accepts --host via direct in-repo import."""
    return bool(SUPPORTS_HOST_FLAG)


def _model_gateway_allowed_top_keys() -> set[str]:
    """Return desk.model_gateway top-level accepted config keys via direct in-repo import."""
    return set(ALLOWED_TOP_KEYS)


def _bridge_meta_path(state) -> Path:
    return _profile_dir(state) / "gateway-bridge.json"


def _read_bridge_meta(state) -> dict:
    p = _bridge_meta_path(state)
    if p.is_symlink() or not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_profile(state, cfg, values=None, meta=None):
    # Validate aggregate PUT as well as incremental edits, before writing any
    # credential or config file. Even a paused group owns its member references.
    if "route_groups" in cfg:
        from .route_groups import validate, validate_plugin_targets

        try:
            groups = validate(cfg["route_groups"], cfg["models"])
        except ValueError:
            raise Fault(409, "该修改与现有路由组冲突，请核对成员、组名和严格会话策略") from None
        try:
            validate_plugin_targets(groups, cfg.get("plugins") or ())
        except ValueError:
            raise Fault(409, "限流和请求头规则按实际成员生效，请使用具体路由名") from None
        # A rule may target a real route named group/legacy. Only explicit
        # group objects are virtual destinations, never valid redirect targets.
        rule_sets = [cfg.get("routing_rules")]
        rule_sets.extend(route.get("rules") for route in cfg["models"].values() if isinstance(route, dict))
        rule_sets.extend(plugin.get("rules") for plugin in cfg.get("plugins") or ()
                         if isinstance(plugin, dict) and plugin.get("enabled") is not False
                         and (plugin.get("type") or plugin.get("name")) == "model_rewrite")
        for rules in rule_sets:
            if rules is not None and not isinstance(rules, list):
                raise Fault(409, "请先在本机修正规则列表格式")
            for rule in rules or ():
                target = rule.get("to") if isinstance(rule, dict) else None
                if isinstance(target, str) and target in groups:
                    raise Fault(409, "路由规则和模型改写不能指向路由组，请改为具体路由")
    # Keep the original text (including comments and manually added entries) for unchanged files.
    changes = {}
    if values is not None:
        changes[_secrets_path(state)] = gateway_profiles.merge_env(_secrets_path(state), values)
    if meta is not None:
        changes[_bridge_meta_path(state)] = gateway_profiles.encode_json({**_read_bridge_meta(state), **meta})
    changes[_config_path(state)] = gateway_profiles.encode_json(cfg)
    return gateway_profiles.commit(changes)


def stop_managed_for_state(state) -> bool:
    """Gracefully terminate the managed local model gateway subprocess for `state`, if any."""
    key = _state_key(state)
    with _MANAGED_LOCK:
        entry = _MANAGED_PROCS.get(key)
        if entry is None:
            return False
    proc = entry.proc
    try:
        if proc.poll() is None:
            terminate_process_tree(proc, force=False)
            try:
                proc.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                terminate_process_tree(proc, force=True)
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
    finally:
        with _MANAGED_LOCK:
            _cleanup_managed_entry_locked(key)
    return True


def stop_managed_for_server(server) -> bool:
    state = getattr(server, "state", None)
    if state is None:
        return False
    return stop_managed_for_state(state)


def _stop_all_managed() -> None:
    with _MANAGED_LOCK:
        keys = list(_MANAGED_PROCS.keys())
    for key in keys:
        try:
            stop_managed_for_state(Path(key))
        except Exception:
            pass


atexit.register(_stop_all_managed)


def start_gateway(server, data=None, environ=None, *, ready_timeout: float = 8.0) -> dict:
    """Spawn or reuse a managed local `python -m desk.model_gateway` subprocess."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise Fault(400, "启动参数须为 JSON 对象")
    extra_keys = set(data) - {"host", "port"}
    if extra_keys:
        raise Fault(400, f"启动模型网关包含未知字段：{', '.join(sorted(extra_keys))}")

    state = Path(server.state)
    cfg_path = _config_path(state)
    if not cfg_path.is_file() or cfg_path.is_symlink():
        raise Fault(400, "尚未初始化本地模型网关配置，请先执行一键初始化")

    cfg = _read_gateway_json(state) or {}
    meta = _read_bridge_meta(state)
    allow_priv = bool(cfg.get("allow_private_network", meta.get("allow_private_network", False)))

    cur_host, cur_port, key, _ = gateway_settings_full(state, environ=environ, server=server)
    if not key or len(key) < 24:
        raise Fault(400, "缺少有效的本地模型网关主密钥 RELAYDESK_MODEL_KEY（至少 24 字符）")

    host = _validate_host(data.get("host", cur_host), allow_private_network=allow_priv)
    if "port" in data and data["port"] is not None:
        raw_p = data["port"]
        if type(raw_p) is not int or not 1 <= raw_p <= 65535:
            raise Fault(400, "port 须为 1 至 65535 的整数")
        port = raw_p
    else:
        port = cur_port

    managed_alive, managed_pid, managed_host, managed_port = _managed_info(state)
    if managed_alive and managed_host == host and managed_port == port and _probe_healthz(host, port, timeout=1.2):
        return {
            "ok": True,
            "running": True,
            "managed_running": True,
            "reused": True,
            "pid": managed_pid,
            "host": host,
            "port": port,
            "endpoints": endpoints_for(host, port),
        }
    if managed_alive:
        stop_managed_for_state(state)

    if _probe_healthz(host, port, timeout=1.0):
        return {
            "ok": True,
            "running": True,
            "managed_running": False,
            "reused": True,
            "pid": None,
            "host": host,
            "port": port,
            "endpoints": endpoints_for(host, port),
        }

    # Prepare child environment: current env + filtered legacy gateway.env + filtered secrets.env (highest priority).
    child_env = dict(os.environ if environ is None else environ)
    for env_src in (parse_env_file(_legacy_env_path(state)), parse_env_file(_secrets_path(state))):
        for ek, ev in env_src.items():
            if _is_safe_secret_env_name(ek, allow_master_key=True):
                child_env[ek] = ev
    child_env["RELAYDESK_MODEL_KEY"] = key
    child_env["RELAYDESK_MODEL_PORT"] = str(port)
    child_env["RELAYDESK_MODEL_HOST"] = host
    child_env["AVALON_STATE_DIR"] = str(state.resolve())
    child_env["RELAYDESK_STATE_DIR"] = str(state.resolve())
    child_env["PYTHONUTF8"] = "1"

    python_exe = str(default_python_executable())
    cmd = [
        python_exe,
        "-X",
        "utf8",
        "-m",
        "desk.model_gateway",
        "--config",
        str(cfg_path.resolve()),
        "--port",
        str(port),
    ]
    if host != DEFAULT_HOST or _model_gateway_supports_host_flag():
        if _model_gateway_supports_host_flag():
            cmd.extend(["--host", host])

    log_path = _profile_dir(state) / "gateway.log"
    ensure_private_dir(log_path.parent, parents=True, exist_ok=True)
    if os.path.lexists(log_path) and log_path.is_symlink():
        raise Fault(400, "拒绝向符号链接写入 gateway.log")
    log_flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        log_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        log_flags |= os.O_BINARY
    try:
        log_fd = os.open(os.fspath(log_path), log_flags, 0o600)
    except OSError as exc:
        raise Fault(500, f"无法打开本地模型网关日志文件：{exc}") from None
    log_handle = os.fdopen(log_fd, "ab")
    ensure_private_file_permissions(log_path, 0o600)
    log_offset = log_handle.tell()

    job = ProcessJobObject()
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name != "nt"),
            creationflags=windows_creationflags(),
        )
        job.assign(proc)
    except OSError as exc:
        log_handle.close()
        job.close()
        raise Fault(500, f"无法启动本地模型网关子进程：{exc}") from None

    secrets_list = [key] + [v for v in child_env.values() if isinstance(v, str) and len(v) >= 12]
    deadline = time.monotonic() + max(1.0, float(ready_timeout))
    ready = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        if _probe_healthz(host, port, timeout=0.6):
            ready = True
            break
        time.sleep(0.12)

    if not ready:
        exited = proc.poll()
        if exited is None:
            terminate_process_tree(proc, force=True)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        log_handle.close()
        job.close()
        snippet = ""
        try:
            with open(log_path, "rb") as rf:
                rf.seek(max(0, log_offset))
                snippet = rf.read(2048).decode("utf-8", errors="replace").strip()
        except OSError:
            snippet = ""
        safe_detail = sanitize_payload(snippet[-300:], secrets_list) if snippet else ""
        if exited is not None:
            msg = f"本地模型网关子进程已退出（code={exited}）" + (f"：{safe_detail}" if safe_detail else "")
            raise Fault(500, msg)
        raise Fault(504, "本地模型网关启动超时，/healthz 未就绪" + (f"：{safe_detail}" if safe_detail else ""))

    state_key = _state_key(state)
    with _MANAGED_LOCK:
        _MANAGED_PROCS[state_key] = _ManagedGateway(
            proc=proc,
            host=host,
            port=port,
            config_path=cfg_path.resolve(),
            log_handle=log_handle,
            job_object=job,
        )

    server.gateway_pending_reload = False
    return {
        "ok": True,
        "running": True,
        "managed_running": True,
        "reused": False,
        "pid": proc.pid,
        "host": host,
        "port": port,
        "endpoints": endpoints_for(host, port),
    }


def stop_gateway(server, data=None, environ=None) -> dict:
    """Gracefully stop the managed model gateway subprocess."""
    if data is not None and (not isinstance(data, dict) or data):
        raise Fault(400, "停止网关请求不需要额外参数")
    stopped = stop_managed_for_server(server)
    if stopped:
        server.gateway_pending_reload = False
    host, port, _, _ = gateway_settings_full(server.state, environ=environ, server=server)
    still_running = False if stopped else _probe_healthz(host, port, timeout=0.6)
    return {
        "ok": True,
        "running": bool(still_running),
        "managed_running": False,
        "stopped": bool(stopped),
        "host": host,
        "port": port,
        "endpoints": endpoints_for(host, port),
    }


def post_init(server, data=None, environ=None) -> dict:
    """One-click atomic initialization of gateway.json + 0600 secrets.env + optional auto-start."""
    with gateway_profiles.writing(server.state):
        return _initialize(server, data, environ)


def _initialize(server, data, environ):
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise Fault(400, "初始化参数须为 JSON 对象")
    extra_keys = set(data) - {"host", "port", "auto_start", "allow_private_network"}
    if extra_keys:
        raise Fault(400, f"初始化参数包含未知字段：{', '.join(sorted(extra_keys))}")

    state = Path(server.state)
    profile_dir = _profile_dir(state)
    ensure_private_dir(profile_dir, parents=True, exist_ok=True)
    cfg_path = _config_path(state)
    sec_path = _secrets_path(state)

    allow_priv = bool(data.get("allow_private_network", False))
    host = _validate_host(data.get("host", DEFAULT_HOST), allow_private_network=allow_priv)
    if "port" in data and data["port"] is not None:
        raw_p = data["port"]
        if type(raw_p) is not int or not 1 <= raw_p <= 65535:
            raise Fault(400, "port 须为 1 至 65535 的整数")
        port = raw_p
    else:
        _, cur_port, _, _ = gateway_settings_full(state, environ=environ, server=server)
        port = cur_port

    auto_start = data.get("auto_start", True)
    if not isinstance(auto_start, bool):
        raise Fault(400, "auto_start 须为布尔值")

    existing_secrets = parse_env_file(sec_path)
    legacy_secrets = parse_env_file(_legacy_env_path(state))
    cfg_existed = cfg_path.is_file() and not cfg_path.is_symlink()

    master_key_once: str | None = None
    existing_master = (
        existing_secrets.get("RELAYDESK_MODEL_KEY")
        or legacy_secrets.get("RELAYDESK_MODEL_KEY")
        or (os.environ if environ is None else environ).get("RELAYDESK_MODEL_KEY")
    )

    secrets_dirty = False
    if not existing_master or len(existing_master.strip()) < 24:
        # 32+ random bytes encoded as URL-safe token (~47 chars).
        master_key_once = "avm_" + secrets.token_urlsafe(32)
        existing_secrets["RELAYDESK_MODEL_KEY"] = master_key_once
        secrets_dirty = True
    elif not existing_secrets.get("RELAYDESK_MODEL_KEY") and legacy_secrets.get("RELAYDESK_MODEL_KEY"):
        existing_secrets["RELAYDESK_MODEL_KEY"] = legacy_secrets["RELAYDESK_MODEL_KEY"]
        secrets_dirty = True

    if not cfg_existed:
        if "AVALON_LOCAL_UPSTREAM_BASE" not in existing_secrets:
            existing_secrets["AVALON_LOCAL_UPSTREAM_BASE"] = "http://127.0.0.1:11434/v1"
            secrets_dirty = True
        existing_secrets["RELAYDESK_MODEL_PORT"] = str(port)
        existing_secrets["RELAYDESK_MODEL_HOST"] = host
        secrets_dirty = True

        allowed_top = _model_gateway_allowed_top_keys()
        default_cfg: dict = {
            "usage_db": _resolve_managed_usage_db(state, {}),
            "plugins": [
                {"type": "usage_metrics"},
                {"type": "privacy_guard", "mode": "mask"},
            ],
            "models": {
                DEFAULT_INIT_ALIAS: {
                    "strategy": "order",
                    "stays": "auto",
                    "cooldown_seconds": 60,
                    "retry_statuses": [429, 500, 502, 503, 504],
                    "upstreams": [
                        {
                            "name": "local-ollama",
                            "model": "llama3.2",
                            "base_url_env": "AVALON_LOCAL_UPSTREAM_BASE",
                            "protocols": ["chat"],
                            "context_window": 128000,
                            "weight": 1.0,
                            "provider": "ollama",
                        }
                    ],
                }
            },
        }
        if "host" in allowed_top:
            default_cfg["host"] = host
        if "port" in allowed_top:
            default_cfg["port"] = port
        if "allow_private_network" in allowed_top:
            default_cfg["allow_private_network"] = allow_priv
        if "allowed_origins" in allowed_top:
            default_cfg["allowed_origins"] = []
        if "protocol_compat_mode" in allowed_top:
            default_cfg["protocol_compat_mode"] = "lenient"
        elif "compat_mode" in allowed_top:
            default_cfg["compat_mode"] = "lenient"

        _save_profile(
            state, default_cfg, existing_secrets,
            {
                "host": host,
                "port": port,
                "allow_private_network": allow_priv,
                "allowed_origins": [],
                "protocol_compat_mode": "lenient",
            },
        )
    elif secrets_dirty:
        gateway_profiles.commit({sec_path: gateway_profiles.merge_env(sec_path, existing_secrets)})

    eff_host, eff_port, _, _ = gateway_settings_full(state, environ=environ, server=server)
    running = False
    managed_running = False
    pid = None
    start_error = None
    if auto_start:
        try:
            started = start_gateway(server, {"host": eff_host, "port": eff_port}, environ=environ)
            running = bool(started.get("running"))
            managed_running = bool(started.get("managed_running"))
            pid = started.get("pid")
        except Fault as exc:
            start_error = str(exc)
    else:
        managed_running, pid, _, _ = _managed_info(state)
        running = _probe_healthz(eff_host, eff_port, timeout=0.6)

    result = {
        "ok": True,
        "initialized": True,
        "created": not cfg_existed,
        "running": running,
        "managed_running": managed_running,
        "pid": pid,
        "master_key": master_key_once,  # Only returned once on first master-key creation.
        "host": eff_host,
        "port": eff_port,
        "endpoints": endpoints_for(eff_host, eff_port),
    }
    if start_error:
        result["start_error"] = start_error
    return result


# ---------------------------------------------------------------------------
# Atomic config read/write (zero plaintext secret echo)
# ---------------------------------------------------------------------------

def _derive_env_name(alias: str, idx: int, suffix: str) -> str:
    clean = SAFE_ENV_SEGMENT_RE.sub("_", alias.upper()).strip("_") or "ROUTE"
    clean = clean[:48]
    candidate = f"AVALON_RT_{clean}_{idx}_{suffix}"
    if not ENV.fullmatch(candidate):
        candidate = f"AVALON_RT_{idx}_{suffix}"
    return candidate


def _unused_env_name(alias, idx, suffix, bindings):
    candidate = _derive_env_name(alias, idx, suffix)
    # Distinct aliases can normalize to the same prefix (for example team-chat and team_chat).
    while candidate in bindings:
        candidate = f"AVALON_PROVIDER_{secrets.token_hex(12).upper()}_{suffix}"
    return candidate


def _sanitize_base_url_display(raw_url: str | None, secrets_to_mask=()) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return ""
    try:
        parsed = parse.urlsplit(raw_url.strip())
        port = parsed.port
    except ValueError:
        return sanitize_payload(raw_url.strip(), secrets_to_mask)
    if parsed.username or parsed.password:
        # Strip embedded userinfo just in case.
        host_part = parsed.hostname or ""
        if ":" in host_part:
            host_part = f"[{host_part}]"
        netloc = f"{host_part}:{port}" if port else host_part
        return f"{parsed.scheme}://{netloc}{parsed.path}"
    return sanitize_payload(raw_url.strip(), secrets_to_mask)


def _has_symlink_component(path: Path, stop_at: Path) -> bool:
    current = path
    stop_abs = Path(os.path.abspath(os.fspath(stop_at)))
    while True:
        if os.path.lexists(current) and current.is_symlink():
            return True
        if Path(os.path.abspath(os.fspath(current))) == stop_abs:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
    return False


def _resolve_managed_usage_db(state: Path, old_cfg: dict | None = None) -> str:
    """Pin gateway usage_db strictly inside the managed state directory and reject symlinks."""
    state_resolved = Path(state).resolve()
    default_db = state_resolved / "gateway-usage.sqlite"
    if _has_symlink_component(default_db, state_resolved):
        raise Fault(400, "拒绝使用符号链接作为 gateway-usage.sqlite")
    if isinstance(old_cfg, dict):
        raw_existing = old_cfg.get("usage_db")
        if isinstance(raw_existing, str) and raw_existing.strip():
            cand = Path(raw_existing.strip())
            if not cand.is_absolute():
                cand = state_resolved / cand
            if not _has_symlink_component(cand, state_resolved):
                try:
                    resolved = cand.resolve()
                    if resolved.is_relative_to(state_resolved) and not (
                        os.path.lexists(resolved) and resolved.is_symlink()
                    ):
                        return str(resolved)
                except OSError:
                    pass
    return str(default_db)


def _validate_base_url(raw_url: str, *, allow_private_network: bool = False) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise Fault(400, "上游 base_url 不能为空")
    cleaned = raw_url.strip().rstrip("/")
    if "\\" in cleaned or any(ord(c) <= 32 for c in cleaned):
        raise Fault(400, "上游 base_url 包含非法字符")
    parsed = _safe_urlsplit(cleaned, error_msg="上游 base_url 格式无效（非法端口或 URL 语法）")
    if not parsed.hostname:
        raise Fault(400, "上游 base_url 必须包含主机名")
    allow_http = _is_loopback_host(parsed.hostname) or (
        allow_private_network and is_private_or_loopback_host(parsed.hostname)
    )
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not (parsed.scheme == "https" or (parsed.scheme == "http" and allow_http))
    ):
        raise Fault(
            400,
            "上游 base_url 须使用 HTTPS 地址或受允许的本地/私网 HTTP 地址（不允许内嵌凭据）"
            if allow_private_network
            else "上游 base_url 须使用 HTTPS 地址或本机回环 HTTP 地址（不允许内嵌凭据）",
        )
    return cleaned


def _collect_secret_values(state, environ=None) -> dict[str, str]:
    merged: dict[str, str] = {}
    env = os.environ if environ is None else environ
    merged.update(parse_env_file(_legacy_env_path(state)))
    merged.update(parse_env_file(_secrets_path(state)))
    for k, v in env.items():
        if isinstance(k, str) and isinstance(v, str):
            merged.setdefault(k, v)
    # Secrets in secrets.env override legacy; explicit environ overrides for runtime lookup.
    return merged


def _upstream_secret_names(cfg):
    """Legacy configurations may use API key variable names without a standard suffix."""
    names = set()
    models = cfg.get("models")
    if not isinstance(models, dict):
        return names
    for route in models.values():
        if not isinstance(route, dict):
            continue
        upstreams = route.get("upstreams")
        for node in upstreams if isinstance(upstreams, list) else [route]:
            if not isinstance(node, dict):
                continue
            for field in ("api_key_env", "model_env", "base_url_env"):
                name = node.get(field)
                if (isinstance(name, str) and name and
                        (field == "api_key_env" or name in _SECRET_ENV_NAMES or name.endswith(_SECRET_ENV_SUFFIXES))):
                    names.add(name)
    return names


def _upstream_keys(state, environ=None):
    names = _upstream_secret_names(_read_gateway_json(state) or {})
    merged = _collect_secret_values(state, environ)
    return {merged[name] for name in names if merged.get(name)}


def _catalog_credentials(server, environ=None):
    # Never take the gateway writer lock while holding the extension writer lock.
    sources = [os.environ if environ is None else environ]
    names = set()
    if os.path.lexists(_profile_dir(server.state)):
        revision = gateway_profiles.revision(server.state)
        raw = gateway_profiles._bytes(_config_path(server.state))
        cfg = gateway_profiles.read_object(raw, "gateway.json") if raw is not None else {}
        # A CLI profile may point anywhere. Do not follow that path or assume
        # the ordinary secrets.env covers credentials used by that gateway.
        if cfg.get("secrets_env", "secrets.env") not in ("secrets.env", "./secrets.env"):
            raise Fault(409, "网关使用独立密钥文件，无法安全核对凭据。仍可管理内置扩展。")
        names = {name.upper() for name in _upstream_secret_names(cfg)}
        sources.extend([gateway_profiles.read_env(_legacy_env_path(server.state)),
                        gateway_profiles.read_env(_secrets_path(server.state))])
        if revision != gateway_profiles.revision(server.state):
            raise Fault(409, "核对凭据时本机配置已变化，请刷新后重试")
    # Keep shadowed values private too, even when a newer binding takes precedence.
    protected = {getattr(server, "model_gateway_key", None)}
    for source in sources:
        protected.update(v for k, v in source.items() if isinstance(k, str) and isinstance(v, str)
                         and (k.upper() in names or k.upper() in _SECRET_ENV_NAMES
                              or k.upper().endswith(_SECRET_ENV_SUFFIXES)))
    return protected


def _check_catalog_request(server, data, environ=None):
    """Guard public metadata and outbound lookups, including custom key formats."""
    from .gateway_changes import contains_credential

    if contains_credential(data, _catalog_credentials(server, environ)):
        raise Fault(400, "公开插件资料中可能包含密钥，请移除后重试")


def _build_sanitized_config(server, environ=None) -> dict:
    from .gateway_changes import contains_credential

    state = Path(server.state)
    cfg = _read_gateway_json(state)
    meta = _read_bridge_meta(state)
    initialized = cfg is not None
    cfg = cfg or {}

    host, port, master_key, _ = gateway_settings_full(state, environ=environ, server=server)
    managed_running, _, _, _ = _managed_info(state)
    running = managed_running or _probe_healthz(host, port, timeout=0.6)
    live_host, live_port = host, port
    # The form edits the next start, even while an old listener is still running.
    host = cfg.get("host", meta.get("host", host))
    port = _parse_port(cfg.get("port", meta.get("port")), default=port)

    allow_priv = bool(cfg.get("allow_private_network", meta.get("allow_private_network", False)))
    allowed_origins = cfg.get("allowed_origins", meta.get("allowed_origins", []))
    if not isinstance(allowed_origins, list):
        allowed_origins = []
    compat_mode = cfg.get("protocol_compat_mode", cfg.get("compat_mode", meta.get("protocol_compat_mode", "lenient")))
    if not isinstance(compat_mode, str) or compat_mode not in VALID_COMPAT_MODES:
        compat_mode = "lenient"

    secrets_env = parse_env_file(_secrets_path(state))
    legacy_env = parse_env_file(_legacy_env_path(state))
    env = os.environ if environ is None else environ

    def _lookup_env(name: str | None) -> str | None:
        if not isinstance(name, str) or not name or not _is_safe_secret_env_name(name):
            return None
        val = secrets_env.get(name)
        if val:
            return val
        val = legacy_env.get(name)
        if val:
            return val
        val = env.get(name)
        return val if val else None

    def _is_secret_env_name(name: str) -> bool:
        upper = name.upper()
        return upper in _SECRET_ENV_NAMES or upper.endswith(_SECRET_ENV_SUFFIXES)

    all_secret_vals = [
        v for k, v in list(secrets_env.items()) + list(legacy_env.items())
        if isinstance(k, str) and _is_secret_env_name(k)
    ]
    if master_key:
        all_secret_vals.append(master_key)
    all_secret_vals.extend(_upstream_keys(state, environ))

    env_key_status: dict[str, dict] = {}
    sanitized_routes: dict[str, dict] = {}
    raw_models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    hidden = False

    for alias, route in raw_models.items():
        if not isinstance(route, dict):
            continue
        if contains_credential(alias, all_secret_vals):
            hidden = True
            continue
        if "upstreams" in route and isinstance(route["upstreams"], list):
            raw_ups = route["upstreams"]
        else:
            raw_ups = [{k: v for k, v in route.items() if k in UPSTREAM_FIELDS}]

        ups_out = []
        for idx, up in enumerate(raw_ups):
            if not isinstance(up, dict):
                continue
            model_env = up.get("model_env")
            model_val = up.get("model") or (_lookup_env(model_env) if model_env else "")
            base_url_env = up.get("base_url_env")
            inline_base = up.get("base_url")
            raw_base_url = (
                inline_base
                if isinstance(inline_base, str) and inline_base.strip()
                else (_lookup_env(base_url_env) if base_url_env else None)
            )
            base_url_val = _sanitize_base_url_display(raw_base_url, all_secret_vals) if raw_base_url else ""
            if contains_credential((model_val, raw_base_url), all_secret_vals):
                hidden = True
                if contains_credential(base_url_val, all_secret_vals):
                    base_url_val = "[REDACTED]"
                if contains_credential(model_val, all_secret_vals):
                    model_val = "[REDACTED]"
            api_key_env = up.get("api_key_env")
            api_key_val = _lookup_env(api_key_env) if api_key_env else None
            has_api_key = bool(api_key_val)
            api_key_hint = _mask_secret_hint(api_key_val) if has_api_key else ""
            if api_key_env:
                env_key_status[api_key_env] = {
                    "configured": has_api_key,
                    "hint": api_key_hint,
                }
            ups_out.append({
                "index": idx,
                "name": up.get("name") or f"{alias}#{idx}",
                "model": model_val or "",
                "model_env": model_env,
                "base_url": base_url_val,
                "base_url_env": base_url_env,
                "api_key_env": api_key_env,
                "has_api_key": has_api_key,
                "api_key_hint": api_key_hint,
                "protocols": list(up.get("protocols") or ["chat"]),
                "context_window": up.get("context_window"),
                "translation_max_tokens": up.get("translation_max_tokens"),
                "weight": up.get("weight", 1.0),
                "input_cost_per_mtok": up.get("input_cost_per_mtok"),
                "output_cost_per_mtok": up.get("output_cost_per_mtok"),
                "cached_cost_per_mtok": up.get("cached_cost_per_mtok"),
                "draining": bool(up.get("draining", False)),
                "quota_limit": up.get("quota_limit"),
                "quota_reset_at": up.get("quota_reset_at"),
                "provider": up.get("provider", ""),
            })

        if not ups_out or len(ups_out) != len(raw_ups):
            hidden = True
            continue
        sanitized_routes[alias] = {
            "strategy": route.get("strategy", "order"),
            "stays": route.get("stays", "auto"),
            "quality_guard": route.get("quality_guard", "observe"),
            "cooldown_seconds": route.get("cooldown_seconds", 60),
            "retry_statuses": list(route.get("retry_statuses") or [429, 500, 502, 503, 504]),
            "paused": bool(route.get("paused", False)),
            "rules": list(route.get("rules") or []),
            "upstreams": ups_out,
        }
        if contains_credential(sanitized_routes[alias], all_secret_vals):
            hidden = True
            public = sanitize_payload(sanitized_routes[alias], all_secret_vals)
            if contains_credential(public, all_secret_vals):
                del sanitized_routes[alias]
            else:
                sanitized_routes[alias] = public

    public_groups = {}
    if "route_groups" in cfg:
        from .route_groups import validate

        try:
            groups = validate(cfg["route_groups"], raw_models)
        except ValueError:
            raise Fault(409, "路由组配置异常，请在本机检查原文件") from None
        for group_alias, spec in groups.items():
            if (contains_credential([group_alias, spec], all_secret_vals)
                    or not all(member in sanitized_routes for member in spec["members"])):
                hidden = True
                continue
            public_groups[group_alias] = spec

    plugins_out = _public_plugins(cfg.get("plugins", []), all_secret_vals)
    reason = ""
    if "enabled_models_env" in cfg or cfg.get("secrets_env", "secrets.env") not in ("secrets.env", "./secrets.env"):
        reason = "此配置通过命令行指定了模型范围或独立密钥文件，请在本机配置文件中管理路由。"
    if hidden:
        reason = "部分路由字段异常或包含疑似凭据，敏感信息已隐藏。请先在本机修正配置。"

    return {
        "ok": True,
        "initialized": initialized,
        "running": running,
        "pending_reload": running and bool(getattr(server, "gateway_pending_reload", False)
                                          or host != live_host or port != live_port),
        "restart_required": running and (host != live_host or port != live_port),
        "managed_running": managed_running,
        "host": host,
        "port": port,
        "allow_private_network": allow_priv,
        "allowed_origins": list(allowed_origins),
        "protocol_compat_mode": compat_mode,
        "endpoints": endpoints_for(host, port),
        "routes": sanitized_routes,
        "route_groups": public_groups,
        "plugins": plugins_out,
        "route_readonly_reason": reason,
        "auto_pools": cfg.get("auto_pools", True),
        "extensions": _public_catalog(server, environ),
        "secrets_status": {
            "master_key_configured": bool(master_key),
            "master_key_hint": _mask_secret_hint(master_key),
            "env_keys": env_key_status,
        },
    }


def get_config(server, environ=None) -> dict:
    with gateway_profiles.reading(server.state) as revision:
        return {**_build_sanitized_config(server, environ=environ), "revision": revision}


def _public_catalog(server, environ=None):
    try:
        return extensions.snapshot(server, environ)
    except Fault:
        # A damaged receipt must not disable routing or key management.
        return {"ok": False, "items": [], "warning": "扩展目录暂时不可用，请在扩展页面检查。"}


def _config_for_http(config):
    # Legacy clients only send one token. Bind their extension edits to both
    # snapshots while letting the current editor use the independent gateway token.
    gateway_revision = config["revision"]
    catalog_revision = config["extensions"].get("revision")
    return {**config, "gateway_revision": gateway_revision,
            "revision": f"{gateway_revision}.{catalog_revision}" if catalog_revision else gateway_revision}


def _public_plugins(entries, masks):
    """Only editor-supported options may be returned. A CLI plugin can hold arbitrary data."""
    from .gateway_changes import contains_credential, plugin_is_managed

    types = [p.get("type") if isinstance(p, dict) else p for p in entries]
    result = []
    for item, name in zip(entries, types):
        managed = plugin_is_managed(item) and types.count(name) == 1 and not contains_credential(item, masks)
        if managed:
            public = sanitize_payload(item, masks)
            if public != item:
                managed = False  # A masked value must never be saved back as an option.
        if not managed:
            known = isinstance(name, str) and (name in _PLUGIN_ALLOWED_FIELDS or name in ("audit_log", "external"))
            public = {"type": name if known else "external",
                      "enabled": not isinstance(item, dict) or item.get("enabled") is not False}
        result.append({**public, "managed": managed})
    return result


_PLUGIN_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "usage_metrics": frozenset({"type", "enabled"}),
    "privacy_guard": frozenset({
        "type",
        "enabled",
        "mode",
        "fail_mode",
        "categories",
        "enabled_categories",
        "entities",
        "allowlist",
        "denylist",
        "custom_labels",
        "l2_backend",
        "l2_model_id",
        "model_id",
        "ollama_model",
        "ollama_url",
        "threshold",
        "idle_timeout_s",
        "l2_timeout_s",
        "cache_max_entries",
    }),
    "model_rewrite": frozenset({"type", "enabled", "rules"}),
    "rate_limit": frozenset({"type", "enabled", "rpm", "per_alias"}),
    "header_inject": frozenset({"type", "enabled", "headers", "aliases"}),
    "agent_budget": frozenset({
        "type",
        "enabled",
        "default_rpm",
        "per_agent_rpm",
        "default_daily_tokens",
        "per_agent_daily_tokens",
        "revoked_agents",
    }),
}


def _validate_loopback_http_url(raw_url: str, *, field_name: str) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise Fault(400, f"{field_name} 须为非空本机回环 HTTP 地址")
    cleaned = raw_url.strip().rstrip("/")
    if "\\" in cleaned or any(ord(c) <= 32 for c in cleaned):
        raise Fault(400, f"{field_name} 包含非法字符")
    parsed = _safe_urlsplit(cleaned, error_msg=f"{field_name} 格式无效（非法端口或 URL 语法）")
    if (
        parsed.scheme.lower() != "http"
        or not parsed.hostname
        or not _is_loopback_host(parsed.hostname)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise Fault(400, f"{field_name} 仅允许本机回环 HTTP 地址")
    return cleaned


def _validate_string_list(raw, *, field_name: str, max_items: int = 256, max_len: int = 256) -> list[str]:
    if not isinstance(raw, list) or len(raw) > max_items:
        raise Fault(400, f"{field_name} 须为不超过 {max_items} 项的字符串数组")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or len(item) > max_len or "\x00" in item:
            raise Fault(400, f"{field_name} 包含无效字符串项")
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return out


def _validate_plugins(raw_plugins) -> list[dict]:
    if not isinstance(raw_plugins, list):
        raise Fault(400, "plugins 须为数组")
    cleaned: list[dict] = []
    for item in raw_plugins:
        if not isinstance(item, dict):
            raise Fault(400, "每个插件配置须为 JSON 对象")
        raw_type = item.get("type")
        raw_name = item.get("name")
        ptype = raw_type if raw_type is not None else raw_name
        if not isinstance(ptype, str) or not ptype.strip():
            raise Fault(400, "插件配置缺少 type 字段")
        ptype = ptype.strip()
        if raw_type is not None and raw_name is not None and (
            not isinstance(raw_name, str) or raw_name.strip() != ptype
        ):
            raise Fault(400, f"插件 {ptype} 的 name 与 type 不一致")
        if ptype == "external":
            raise Fault(400, "不允许通过 HTTP 控制面配置 external 插件")
        if ptype == "audit_log":
            raise Fault(400, "不允许通过 HTTP 控制面配置 audit_log 插件或自定义审计日志路径")
        allowed_keys = _PLUGIN_ALLOWED_FIELDS.get(ptype)
        if allowed_keys is None:
            raise Fault(400, f"不支持的插件类型：{ptype}")

        submitted_keys = set(item.keys()) - ({"name"} if raw_name is not None else set())
        unknown = submitted_keys - allowed_keys
        if unknown:
            raise Fault(400, f"插件 {ptype} 包含不允许通过控制面配置的字段：{', '.join(sorted(unknown))}")

        entry: dict = {"type": ptype}
        if "enabled" in item:
            if not isinstance(item["enabled"], bool):
                raise Fault(400, f"插件 {ptype} 的 enabled 须为布尔值")
            entry["enabled"] = item["enabled"]

        if ptype == "privacy_guard":
            mode = item.get("mode", "mask")
            if not isinstance(mode, str) or mode not in VALID_PRIVACY_MODES:
                raise Fault(400, "privacy_guard.mode 仅支持 off / block / redact / mask")
            entry["mode"] = mode

            fail_mode = item.get("fail_mode", "open")
            if not isinstance(fail_mode, str) or fail_mode not in {"open", "closed"}:
                raise Fault(400, "privacy_guard.fail_mode 仅支持 open 或 closed")
            entry["fail_mode"] = fail_mode

            for cat_key in ("categories", "enabled_categories", "entities"):
                if cat_key in item and item[cat_key] is not None:
                    raw_cats = item[cat_key]
                    if isinstance(raw_cats, list):
                        entry[cat_key] = _validate_string_list(raw_cats, field_name=f"privacy_guard.{cat_key}", max_items=64, max_len=64)
                    elif isinstance(raw_cats, dict):
                        if len(raw_cats) > 64:
                            raise Fault(400, f"privacy_guard.{cat_key} 键数量过多")
                        clean_map = {}
                        for ck, cv in raw_cats.items():
                            if not isinstance(ck, str) or not ck.strip() or len(ck) > 64 or any(ord(c) < 32 for c in ck):
                                raise Fault(400, f"privacy_guard.{cat_key} 包含无效类别名")
                            if not isinstance(cv, bool):
                                raise Fault(400, f"privacy_guard.{cat_key} 的值须为布尔值")
                            clean_map[ck.strip()] = cv
                        entry[cat_key] = clean_map
                    else:
                        raise Fault(400, f"privacy_guard.{cat_key} 须为字符串数组或布尔键值对象")

            for list_key in ("allowlist", "denylist", "custom_labels"):
                if list_key in item and item[list_key] is not None:
                    entry[list_key] = _validate_string_list(item[list_key], field_name=f"privacy_guard.{list_key}")

            if "l2_backend" in item and item["l2_backend"] is not None:
                raw_b = item["l2_backend"]
                if not isinstance(raw_b, str) or raw_b.strip().lower() not in VALID_PRIVACY_L2_BACKENDS:
                    raise Fault(400, "privacy_guard.l2_backend 仅支持 none / off / onnx / ollama / pf_serve")
                entry["l2_backend"] = raw_b.strip().lower()

            for mid_key in ("l2_model_id", "model_id"):
                if mid_key in item and item[mid_key] is not None:
                    raw_mid = item[mid_key]
                    if not isinstance(raw_mid, str):
                        raise Fault(400, f"privacy_guard.{mid_key} 须为字符串")
                    trimmed_mid = raw_mid.strip()
                    if trimmed_mid:
                        if not PRIVACY_MODEL_ID_RE.fullmatch(trimmed_mid):
                            raise Fault(400, f"privacy_guard.{mid_key} 格式无效")
                        entry[mid_key] = trimmed_mid

            if entry.get("l2_backend") == "onnx":
                try:
                    from .privacy_models import PRIVACY_MODEL_CATALOG
                except ImportError:
                    PRIVACY_MODEL_CATALOG = {}
                for mid_key in ("l2_model_id", "model_id"):
                    mid_val = entry.get(mid_key)
                    if not mid_val:
                        continue
                    spec = PRIVACY_MODEL_CATALOG.get(mid_val) if isinstance(PRIVACY_MODEL_CATALOG, dict) else None
                    if "gliner" in mid_val.lower() or (isinstance(spec, dict) and spec.get("supported") is False):
                        reason = (
                            spec.get("unsupported_reason")
                            if isinstance(spec, dict) and spec.get("unsupported_reason")
                            else "该模型尚未受 ONNX 推理引擎支持，请改用已支持的 CheezOne 中文 ONNX 模型或 Ollama 后端"
                        )
                        raise Fault(400, f"privacy_guard.{mid_key} 不可启用：{reason}")

            if "ollama_model" in item and item["ollama_model"] is not None:
                raw_om = item["ollama_model"]
                if not isinstance(raw_om, str) or len(raw_om.strip()) > 128 or any(ord(c) < 32 for c in raw_om):
                    raise Fault(400, "privacy_guard.ollama_model 格式无效")
                if raw_om.strip():
                    entry["ollama_model"] = raw_om.strip()

            if "ollama_url" in item and item["ollama_url"] is not None:
                raw_ou = item["ollama_url"]
                if not isinstance(raw_ou, str):
                    raise Fault(400, "privacy_guard.ollama_url 须为字符串")
                if raw_ou.strip():
                    entry["ollama_url"] = _validate_loopback_http_url(raw_ou, field_name="privacy_guard.ollama_url")

            if "threshold" in item and item["threshold"] is not None:
                th = item["threshold"]
                if not isinstance(th, (int, float)) or isinstance(th, bool) or not (0.0 < float(th) <= 1.0):
                    raise Fault(400, "privacy_guard.threshold 须为 (0, 1] 之间的数值")
                entry["threshold"] = float(th)

            if "idle_timeout_s" in item and item["idle_timeout_s"] is not None:
                it = item["idle_timeout_s"]
                if not isinstance(it, (int, float)) or isinstance(it, bool) or not (0.0 <= float(it) <= 86400.0):
                    raise Fault(400, "privacy_guard.idle_timeout_s 须为 0 至 86400 之间的数值")
                entry["idle_timeout_s"] = float(it)

            if "l2_timeout_s" in item and item["l2_timeout_s"] is not None:
                lt = item["l2_timeout_s"]
                if not isinstance(lt, (int, float)) or isinstance(lt, bool) or not (0.0 < float(lt) <= 60.0):
                    raise Fault(400, "privacy_guard.l2_timeout_s 须为 (0, 60] 之间的数值")
                entry["l2_timeout_s"] = float(lt)

            if "cache_max_entries" in item and item["cache_max_entries"] is not None:
                cm = item["cache_max_entries"]
                if type(cm) is not int or not (0 <= cm <= 100000):
                    raise Fault(400, "privacy_guard.cache_max_entries 须为 0 至 100000 的整数")
                entry["cache_max_entries"] = cm

        elif ptype == "model_rewrite":
            rules = item.get("rules")
            if not isinstance(rules, list) or not rules:
                raise Fault(400, "model_rewrite.rules 须为非空规则数组")
            clean_rules = []
            for r in rules:
                if not isinstance(r, dict) or set(r.keys()) != {"match", "to"}:
                    raise Fault(400, "model_rewrite 每条规则仅允许 match 与 to 字段")
                m_val, t_val = r["match"], r["to"]
                if (
                    not isinstance(m_val, str) or not m_val.strip() or any(ord(c) < 32 for c in m_val)
                    or not isinstance(t_val, str) or not t_val.strip() or any(ord(c) < 32 for c in t_val)
                ):
                    raise Fault(400, "model_rewrite 的 match 与 to 须为非空单行字符串")
                clean_rules.append({"match": m_val.strip(), "to": t_val.strip()})
            entry["rules"] = clean_rules

        elif ptype == "rate_limit":
            if "rpm" in item and item["rpm"] is not None:
                if type(item["rpm"]) is not int or item["rpm"] < 1:
                    raise Fault(400, "rate_limit.rpm 须为正整数")
                entry["rpm"] = item["rpm"]
            if "per_alias" in item and item["per_alias"] is not None:
                pa = item["per_alias"]
                if not isinstance(pa, dict):
                    raise Fault(400, "rate_limit.per_alias 须为键值对象")
                clean_pa = {}
                for ak, av in pa.items():
                    if not isinstance(ak, str) or not ak.strip() or type(av) is not int or av < 1:
                        raise Fault(400, "rate_limit.per_alias 键须为非空字符串且值为正整数")
                    clean_pa[ak.strip()] = av
                entry["per_alias"] = clean_pa

        elif ptype == "header_inject":
            hdrs = item.get("headers")
            if not isinstance(hdrs, dict) or not hdrs:
                raise Fault(400, "header_inject.headers 须为非空对象")
            clean_hdrs = {}
            for hk, hv in hdrs.items():
                if not isinstance(hk, str) or not isinstance(hv, str) or not hk.strip():
                    raise Fault(400, "header_inject.headers 键值须为字符串")
                if hk.strip().lower() in FORBIDDEN_INJECT_HEADERS or any(c in hk + hv for c in ("\r", "\n", "\x00")):
                    raise Fault(400, f"header_inject 禁止注入请求头：{hk}")
                clean_hdrs[hk.strip()] = hv.strip()
            entry["headers"] = clean_hdrs
            if "aliases" in item and item["aliases"] is not None:
                entry["aliases"] = _validate_string_list(item["aliases"], field_name="header_inject.aliases", max_items=128, max_len=160)

        elif ptype == "agent_budget":
            for int_field in ("default_rpm", "default_daily_tokens"):
                if int_field in item and item[int_field] is not None:
                    val = item[int_field]
                    if type(val) is not int or val < 1:
                        raise Fault(400, f"agent_budget.{int_field} 须为正整数")
                    entry[int_field] = val
            for map_field in ("per_agent_rpm", "per_agent_daily_tokens"):
                if map_field in item and item[map_field] is not None:
                    raw_m = item[map_field]
                    if not isinstance(raw_m, dict):
                        raise Fault(400, f"agent_budget.{map_field} 须为键值对象")
                    clean_m = {}
                    for mk, mv in raw_m.items():
                        if not isinstance(mk, str) or not mk.strip() or type(mv) is not int or mv < 1:
                            raise Fault(400, f"agent_budget.{map_field} 键须为非空字符串且值为正整数")
                        clean_m[mk.strip()] = mv
                    entry[map_field] = clean_m
            if "revoked_agents" in item and item["revoked_agents"] is not None:
                entry["revoked_agents"] = _validate_string_list(
                    item["revoked_agents"], field_name="agent_budget.revoked_agents", max_items=256, max_len=64
                )

        cleaned.append(entry)
    return cleaned


def _route_binding_names(models):
    for route in models.values():
        if not isinstance(route, dict):
            continue
        upstreams = route.get("upstreams", [route])
        if not isinstance(upstreams, list):
            continue
        for up in upstreams:
            if isinstance(up, dict):
                for field in ("model_env", "base_url_env", "api_key_env"):
                    name = up.get(field)
                    if isinstance(name, str) and name.strip():
                        yield name.strip()


def _reject_gateway_mask(value):
    if "[REDACTED]" in value or "••••" in value:
        raise Fault(400, "不可保存已遮掩的值，请填写原始内容或留空保留密钥")


def _normalize_routes_for_save(
    raw_routes,
    existing_secrets: dict[str, str],
    updated_secrets: dict[str, str],
    master_key: str | None,
    old_models: dict | None = None,
    *,
    allow_private_network: bool = False,
    forbidden_keys: set[str] | None = None,
) -> dict:
    from collections import Counter

    if not isinstance(raw_routes, dict) or not raw_routes:
        raise Fault(400, "至少需要配置一条模型路由")
    old_models_map = old_models if isinstance(old_models, dict) else {}
    bindings = Counter(_route_binding_names(old_models_map))
    effective = existing_secrets | updated_secrets
    reserved = effective.keys() | bindings.keys() | set(_route_binding_names(raw_routes))
    assignments = []
    retained_keys = []
    normalized_models: dict[str, dict] = {}
    for alias, route in raw_routes.items():
        if not isinstance(alias, str) or not MODELS.fullmatch(alias):
            raise Fault(400, f"模型路由别名无效：{alias}")
        if not isinstance(route, dict):
            raise Fault(400, f"路由 {alias} 的配置须为 JSON 对象")

        old_route = old_models_map.get(alias) if isinstance(old_models_map.get(alias), dict) else {}
        if isinstance(old_route.get("upstreams"), list):
            old_ups = [u for u in old_route["upstreams"] if isinstance(u, dict)]
        elif old_route:
            old_ups = [old_route]
        else:
            old_ups = []

        strategy = route.get("strategy", "order")
        if strategy not in STRATEGIES:
            raise Fault(400, f"路由 {alias} 使用了不支持的调度策略：{strategy}")
        guard = route.get("quality_guard", old_route.get("quality_guard", "observe"))
        if guard not in ("observe", "strict"):
            raise Fault(400, "质量保护只能选择观测或严格模式")
        stays = route.get("stays", "auto")
        if stays not in STAYS_MODES:
            raise Fault(400, f"路由 {alias} 使用了不支持的粘性模式：{stays}")
        cooldown = route.get("cooldown_seconds", 60)
        if not isinstance(cooldown, (int, float)) or isinstance(cooldown, bool) or cooldown < 0:
            raise Fault(400, f"路由 {alias} 的 cooldown_seconds 须为非负数")
        retry_statuses = route.get("retry_statuses")
        if retry_statuses is not None:
            if not isinstance(retry_statuses, list) or any(type(c) is not int or not 400 <= c < 600 for c in retry_statuses):
                raise Fault(400, f"路由 {alias} 的 retry_statuses 须为 400-599 整数数组")
        paused = route.get("paused", False)
        if not isinstance(paused, bool):
            raise Fault(400, f"路由 {alias} 的 paused 须为布尔值")

        if "upstreams" in route:
            raw_ups = route.get("upstreams")
            if not isinstance(raw_ups, list) or not raw_ups:
                raise Fault(400, f"路由 {alias} 至少需要一个上游节点")
        else:
            raw_ups = [route]

        clean_ups: list[dict] = []
        for idx, up in enumerate(raw_ups):
            if not isinstance(up, dict):
                raise Fault(400, f"路由 {alias} 上游 #{idx} 须为 JSON 对象")
            out_up: dict = {}
            name = up.get("name") or f"{alias}#{idx}"
            if not isinstance(name, str) or not name.strip():
                raise Fault(400, f"路由 {alias} 上游 #{idx} 名称不能为空")
            _reject_gateway_mask(name)
            out_up["name"] = name.strip()

            prev_up = next((u for u in old_ups if u.get("name") == out_up["name"]), None)
            if prev_up is None and idx < len(old_ups):
                prev_up = old_ups[idx]

            # Model or model_env
            model_val = up.get("model")
            model_env = up.get("model_env")
            if isinstance(model_val, str) and model_val.strip():
                if not MODELS.fullmatch(model_val.strip()):
                    raise Fault(400, f"路由 {alias} 上游 #{idx} 模型 ID 无效")
                out_up["model"] = model_val.strip()
            elif isinstance(model_env, str) and model_env.strip():
                out_up["model_env"] = _validate_safe_secret_env_name(
                    model_env.strip(),
                    allow_master_key=False,
                    context=f"路由 {alias} 上游 #{idx} model_env",
                )
            else:
                raise Fault(400, f"路由 {alias} 上游 #{idx} 必须指定 model 或 model_env")

            # Base URL or base_url_env
            base_url = up.get("base_url")
            base_url_env = up.get("base_url_env")
            if isinstance(base_url, str) and base_url.strip():
                _reject_gateway_mask(base_url)
                clean_url = _validate_base_url(base_url, allow_private_network=allow_private_network)
                prev_base_env = prev_up.get("base_url_env") if isinstance(prev_up, dict) else None
                env_name = (
                    base_url_env.strip()
                    if isinstance(base_url_env, str) and base_url_env.strip()
                    else (
                        prev_base_env
                        if isinstance(prev_base_env, str) and _is_safe_secret_env_name(prev_base_env, allow_master_key=False)
                        else _unused_env_name(alias, idx, "BASE", reserved)
                    )
                )
                env_name = _validate_safe_secret_env_name(
                    env_name,
                    allow_master_key=False,
                    context=f"路由 {alias} 上游 #{idx} base_url_env",
                )
                out_up["base_url_env"] = env_name
                reserved.add(env_name)
                assignments.append((alias, idx, out_up, "base_url_env", clean_url))
            elif isinstance(base_url_env, str) and base_url_env.strip():
                out_up["base_url_env"] = _validate_safe_secret_env_name(
                    base_url_env.strip(),
                    allow_master_key=False,
                    context=f"路由 {alias} 上游 #{idx} base_url_env",
                )
            else:
                raise Fault(400, f"路由 {alias} 上游 #{idx} 必须指定 base_url 或 base_url_env")

            # API Key (write-only) or api_key_env (preserve existing secret if blank/omitted)
            raw_api_key = up.get("api_key")
            api_key_env = up.get("api_key_env")
            prev_key_env = prev_up.get("api_key_env") if isinstance(prev_up, dict) else None
            if prev_key_env and not up.get("clear_api_key"):
                retained_keys.append((prev_up, out_up, raw_api_key))
            if isinstance(raw_api_key, str) and raw_api_key.strip():
                secret_val = raw_api_key.strip()
                _reject_gateway_mask(secret_val)
                if any(ch in secret_val for ch in ("\r", "\n", "\x00")):
                    raise Fault(400, f"路由 {alias} 上游 #{idx} API Key 包含非法字符")
                disallowed_master = set(forbidden_keys or ())
                if master_key:
                    disallowed_master.add(master_key)
                if secret_val in disallowed_master:
                    raise Fault(400, "上游提供商 API Key 不得与网关主密钥相同")
                key_env_name = (
                    api_key_env.strip()
                    if isinstance(api_key_env, str) and api_key_env.strip()
                    else (
                        prev_key_env
                        if isinstance(prev_key_env, str) and _is_safe_secret_env_name(prev_key_env, allow_master_key=False)
                        else _unused_env_name(alias, idx, "KEY", reserved)
                    )
                )
                key_env_name = _validate_safe_secret_env_name(
                    key_env_name,
                    allow_master_key=False,
                    context=f"路由 {alias} 上游 #{idx} api_key_env",
                )
                out_up["api_key_env"] = key_env_name
                reserved.add(key_env_name)
                assignments.append((alias, idx, out_up, "api_key_env", secret_val))
            elif not up.get("clear_api_key") and isinstance(api_key_env, str) and api_key_env.strip():
                out_up["api_key_env"] = _validate_safe_secret_env_name(
                    api_key_env.strip(),
                    allow_master_key=False,
                    context=f"路由 {alias} 上游 #{idx} api_key_env",
                )
                # Preserve existing secret value untouched when user left api_key empty.
            elif not up.get("clear_api_key"):
                # Only an existing binding can retain its key. A matching derived name may belong to another alias.
                if isinstance(prev_key_env, str) and _is_safe_secret_env_name(prev_key_env, allow_master_key=False):
                    out_up["api_key_env"] = prev_key_env

            # Protocols
            protocols = up.get("protocols", ["chat"])
            if not isinstance(protocols, list) or not protocols or any(
                not isinstance(p, str) or p not in SUPPORTED_PROTOCOLS for p in protocols
            ):
                raise Fault(400, f"路由 {alias} 上游 #{idx} protocols 须为 {SUPPORTED_PROTOCOLS} 的非空子集")
            out_up["protocols"] = list(dict.fromkeys(protocols))

            # Optional numeric/meta fields
            if up.get("context_window") is not None:
                cw = up["context_window"]
                if type(cw) is not int or cw < 1:
                    raise Fault(400, f"路由 {alias} 上游 #{idx} context_window 须为正整数")
                out_up["context_window"] = cw
            if up.get("translation_max_tokens") is not None:
                tmt = up["translation_max_tokens"]
                if type(tmt) is not int or not 1 <= tmt <= 1048576:
                    raise Fault(400, f"路由 {alias} 上游 #{idx} translation_max_tokens 无效")
                out_up["translation_max_tokens"] = tmt
            if up.get("weight") is not None:
                w = up["weight"]
                if not isinstance(w, (int, float)) or isinstance(w, bool) or w <= 0:
                    raise Fault(400, f"路由 {alias} 上游 #{idx} weight 须为正数")
                out_up["weight"] = float(w)
            for ck in ("input_cost_per_mtok", "output_cost_per_mtok", "cached_cost_per_mtok"):
                if up.get(ck) is not None:
                    cv = up[ck]
                    if not isinstance(cv, (int, float)) or isinstance(cv, bool) or cv < 0:
                        raise Fault(400, f"路由 {alias} 上游 #{idx} {ck} 须为非负数")
                    out_up[ck] = float(cv)
            if "draining" in up and up["draining"] is not None:
                if not isinstance(up["draining"], bool):
                    raise Fault(400, f"路由 {alias} 上游 #{idx} draining 须为布尔值")
                out_up["draining"] = up["draining"]
            if up.get("quota_limit") is not None:
                ql = up["quota_limit"]
                if type(ql) is not int or ql < 1:
                    raise Fault(400, f"路由 {alias} 上游 #{idx} quota_limit 须为正整数")
                out_up["quota_limit"] = ql
            if up.get("quota_reset_at") is not None:
                if not isinstance(up["quota_reset_at"], str):
                    raise Fault(400, f"路由 {alias} 上游 #{idx} quota_reset_at 须为字符串")
                out_up["quota_reset_at"] = up["quota_reset_at"]
            if up.get("provider") is not None:
                if not isinstance(up["provider"], str):
                    raise Fault(400, f"路由 {alias} 上游 #{idx} provider 须为字符串")
                _reject_gateway_mask(up["provider"])
                out_up["provider"] = up["provider"].strip().lower()

            clean_ups.append(out_up)

        pool_entry: dict = {
            "strategy": strategy,
            "stays": stays,
            **({"quality_guard": guard} if "quality_guard" in route or "quality_guard" in old_route else {}),
            "cooldown_seconds": cooldown,
            "paused": paused,
            "upstreams": clean_ups,
        }
        if retry_statuses is not None:
            pool_entry["retry_statuses"] = list(retry_statuses)
        if "rules" in route and route["rules"] is not None:
            if not isinstance(route["rules"], list):
                raise Fault(400, f"路由 {alias} 的 rules 须为数组")
            for r_idx, rule in enumerate(route["rules"]):
                try:
                    validate_routing_rule(rule)
                except ValueError as exc:
                    raise Fault(400, f"路由 {alias} 规则 #{r_idx} 无效：{exc}") from None
            if route["rules"]:
                pool_entry["rules"] = route["rules"]
        normalized_models[alias] = pool_entry

    # Resolve all bindings before applying literals. A legacy client can send both
    # the original reference and a changed value for one member of a shared pool.
    bindings |= Counter(_route_binding_names(normalized_models))
    for alias, idx, node, field, value in assignments:
        name = node[field]
        current = effective.get(name)
        if current == value or (field == "base_url_env" and current and current.rstrip("/") == value):
            continue  # Do not copy unchanged environment-only values into secrets.env.
        if name in effective and bindings[name] > 1:
            suffix = "BASE" if field == "base_url_env" else "KEY"
            name = node[field] = _unused_env_name(alias, idx, suffix, reserved)
            reserved.add(name)
        elif name not in effective and name in updated_secrets and updated_secrets[name] != value:
            raise Fault(409, "同一变量收到多个不同的值，请为各上游指定独立变量")
        updated_secrets[name] = value

    final_values = effective | updated_secrets
    for previous, node, api_key in retained_keys:
        original_base = previous.get("base_url") or existing_secrets.get(previous.get("base_url_env"))
        target_base = final_values.get(node["base_url_env"])
        if original_base or target_base:
            moved = (original_base or "").rstrip("/") != (target_base or "").rstrip("/")
        else:
            moved = previous.get("base_url_env") != node["base_url_env"]
        if moved and (not isinstance(api_key, str) or not api_key.strip()
                      or api_key.strip() == existing_secrets.get(previous["api_key_env"])):
            raise Fault(400, "更改上游地址时请提供新的 API Key，不能自动沿用之前的凭据")
    return normalized_models


def put_config(server, data, environ=None) -> dict:
    """Validate and atomically save gateway.json + 0600 secrets.env, reload or restart if running."""
    if not isinstance(data, dict):
        raise Fault(400, "网关配置须为 JSON 对象")
    payload = dict(data)
    revision = payload.pop("revision", None)
    if "change" in payload and (not isinstance(revision, str) or not revision):
        raise Fault(409, "缺少配置版本，请刷新后再操作")
    catalog_revision = ""
    if isinstance(revision, str):
        revision, _, catalog_revision = revision.partition(".")
    with gateway_profiles.writing(server.state, revision):
        if "change" in payload:
            if set(payload) != {"change"} or not isinstance(payload["change"], dict):
                raise Fault(400, "单项修改不能同时提交整份网关配置")
            if payload["change"].get("kind") == "extension":
                extensions.save(server, {"revision": catalog_revision, "change": payload["change"]}, environ,
                                gateway_locked=True)
                return {**get_config(server, environ), "reloaded": False, "extension_saved": True}
            return _edit_item(server, payload["change"], environ)
        return _put_config(server, payload, environ)


def _edit_item(server, change, environ):
    from .gateway_changes import apply_change

    template = nullcontext()
    if "template_revision" in change:
        if change.get("kind") != "route" or change.get("action") != "create":
            raise Fault(400, "仅从模板新增供应商时可以提交模板版本。")
        change = dict(change)
        template = extensions.using_template(server, change.pop("template_revision"), environ)
    state = server.state
    cfg = _read_gateway_json(state)
    if not cfg:
        raise Fault(409, "请先初始化本地模型网关，再添加路由或启用网关插件")
    host, port, master, _ = gateway_settings_full(state, environ, server)
    if not master:
        raise Fault(409, "请先初始化网关主密钥")
    values = parse_env_file(_secrets_path(state))
    previous = dict(values)
    apply_change(change, cfg=cfg, secrets_env=values, environ=_collect_secret_values(state, environ),
                 master_key=master)
    with template:
        _save_profile(state, cfg, values if values != previous else None)
    running = _managed_info(state)[0] or _probe_healthz(host, port, timeout=0.6)
    return _apply_saved_config(server, environ, cfg, old_host=host, old_port=port, old_master_key=master,
                               new_host=host, new_port=port, was_running=running)


def _put_config(server, data, environ):
    if "usage_db" in data:
        raise Fault(400, "不允许通过 HTTP 控制面覆写 usage_db 路径")
    allowed_fields = {
        "host",
        "port",
        "allow_private_network",
        "allowed_origins",
        "protocol_compat_mode",
        "compat_mode",
        "strip_unrepresentable_controls",
        "routes",
        "models",
        "plugins",
        "privacy_guard",
        "secrets",
        "auto_restart",
        "auto_pools",
        "auto_pool_strategy",
        "routing_rules",
    }
    unknown = set(data) - allowed_fields
    if unknown:
        raise Fault(400, f"网关配置包含不支持的字段：{', '.join(sorted(unknown))}")

    state = Path(server.state)
    ensure_private_dir(_profile_dir(state), parents=True, exist_ok=True)
    old_cfg = _read_gateway_json(state) or {}
    old_meta = _read_bridge_meta(state)
    old_host, old_port, old_master_key, _ = gateway_settings_full(state, environ=environ, server=server)
    was_managed, _, _, _ = _managed_info(state)
    was_running = was_managed or _probe_healthz(old_host, old_port, timeout=0.6)

    allow_priv = data.get("allow_private_network", old_cfg.get("allow_private_network", old_meta.get("allow_private_network", False)))
    if not isinstance(allow_priv, bool):
        raise Fault(400, "allow_private_network 须为布尔值")

    saved_host = old_cfg.get("host", old_meta.get("host", old_host))
    new_host = _validate_host(data.get("host", saved_host), allow_private_network=allow_priv)
    if "port" in data and data["port"] is not None:
        raw_p = data["port"]
        if type(raw_p) is not int or not 1 <= raw_p <= 65535:
            raise Fault(400, "port 须为 1 至 65535 的整数")
        new_port = raw_p
    else:
        new_port = _parse_port(old_cfg.get("port", old_meta.get("port")), default=old_port)

    if "allowed_origins" in data:
        new_origins = _validate_allowed_origins(data["allowed_origins"])
    else:
        new_origins = _validate_allowed_origins(old_cfg.get("allowed_origins", old_meta.get("allowed_origins", [])))

    compat_raw = data.get("protocol_compat_mode", data.get("compat_mode"))
    if compat_raw is not None:
        new_compat = _validate_compat_mode(compat_raw)
    else:
        new_compat = _validate_compat_mode(
            old_cfg.get("protocol_compat_mode", old_cfg.get("compat_mode", old_meta.get("protocol_compat_mode", "lenient")))
        )

    existing_secrets = parse_env_file(_secrets_path(state))
    # Preserve local variables byte-for-byte. Child processes still receive an allowlisted subset.
    updated_secrets = dict(existing_secrets)

    # Apply top-level write-only secrets map (empty string / None leaves existing untouched).
    if "secrets" in data and data["secrets"] is not None:
        if not isinstance(data["secrets"], dict):
            raise Fault(400, "secrets 须为键值对象")
        for env_name, env_val in data["secrets"].items():
            _validate_safe_secret_env_name(env_name, allow_master_key=True, context="密钥变量")
            if env_val is None:
                continue
            if not isinstance(env_val, str):
                raise Fault(400, f"密钥变量 {env_name} 的值须为字符串")
            trimmed = env_val.strip()
            if not trimmed:
                # Preserve existing secret when user submits empty string.
                continue
            _reject_gateway_mask(trimmed)
            if any(ch in trimmed for ch in ("\r", "\n", "\x00")):
                raise Fault(400, f"密钥变量 {env_name} 包含非法字符")
            if env_name == "RELAYDESK_MODEL_KEY" and len(trimmed) < 24:
                raise Fault(400, "网关主密钥 RELAYDESK_MODEL_KEY 至少需要 24 个字符")
            updated_secrets[env_name] = trimmed

    effective_master_key = updated_secrets.get("RELAYDESK_MODEL_KEY") or old_master_key
    forbidden_master_keys = {k for k in (old_master_key, effective_master_key) if k}

    # Routes / models
    raw_routes = data.get("routes") if "routes" in data else data.get("models")
    if raw_routes is not None:
        new_models = _normalize_routes_for_save(
            raw_routes,
            _collect_secret_values(state, environ),
            updated_secrets,
            effective_master_key,
            old_models=old_cfg.get("models"),
            allow_private_network=allow_priv,
            forbidden_keys=forbidden_master_keys,
        )
    else:
        if isinstance(old_cfg.get("models"), dict) and old_cfg["models"]:
            new_models = old_cfg["models"]
        else:
            raise Fault(400, "请至少配置一条模型路由")

    if not allow_priv and (old_cfg.get("allow_private_network") or old_meta.get("allow_private_network")):
        current_env = _collect_secret_values(state, environ) | updated_secrets
        for route in new_models.values():
            for node in route.get("upstreams") or [route]:
                url = node.get("base_url") or current_env.get(node.get("base_url_env"))
                if url:
                    try:
                        _validate_base_url(url)
                    except Fault:
                        raise Fault(409, "仍有上游依赖私网或不合规地址，请先调整地址再关闭私网访问") from None

    # Plugins + optional privacy_guard shorthand
    if "plugins" in data and data["plugins"] is not None:
        new_plugins = _validate_plugins(data["plugins"])
    else:
        new_plugins = list(old_cfg.get("plugins") or [])

    if "privacy_guard" in data and data["privacy_guard"] is not None:
        if not isinstance(data["privacy_guard"], dict):
            raise Fault(400, "privacy_guard 须为 JSON 对象")
        pg = dict(data["privacy_guard"])
        pg["type"] = "privacy_guard"
        validated_pg = _validate_plugins([pg])[0]
        replaced = False
        for i, item in enumerate(new_plugins):
            if isinstance(item, dict) and (item.get("type") or item.get("name")) == "privacy_guard":
                new_plugins[i] = validated_pg
                replaced = True
                break
        if not replaced:
            new_plugins.append(validated_pg)

    updated_secrets["RELAYDESK_MODEL_PORT"] = str(new_port)
    updated_secrets["RELAYDESK_MODEL_HOST"] = new_host

    allowed_top = _model_gateway_allowed_top_keys()
    new_cfg: dict = {
        **old_cfg,
        "usage_db": old_cfg["usage_db"] if "usage_db" in old_cfg else _resolve_managed_usage_db(state),
        "models": new_models,
        "plugins": new_plugins,
    }
    if "auto_pools" in data:
        if not isinstance(data["auto_pools"], bool):
            raise Fault(400, "auto_pools 须为布尔值")
        new_cfg["auto_pools"] = data["auto_pools"]
    elif "auto_pools" in old_cfg:
        new_cfg["auto_pools"] = old_cfg["auto_pools"]
    if "auto_pool_strategy" in data:
        if data["auto_pool_strategy"] not in STRATEGIES:
            raise Fault(400, "不支持的 auto_pool_strategy")
        new_cfg["auto_pool_strategy"] = data["auto_pool_strategy"]
    elif "auto_pool_strategy" in old_cfg:
        new_cfg["auto_pool_strategy"] = old_cfg["auto_pool_strategy"]
    if "routing_rules" in data and data["routing_rules"] is not None:
        if not isinstance(data["routing_rules"], list):
            raise Fault(400, "routing_rules 须为数组")
        for r_idx, rule in enumerate(data["routing_rules"]):
            try:
                validate_routing_rule(rule)
            except ValueError as exc:
                raise Fault(400, f"全局 routing_rules 规则 #{r_idx} 无效：{exc}") from None
        new_cfg["routing_rules"] = data["routing_rules"]
    elif "routing_rules" in old_cfg:
        new_cfg["routing_rules"] = old_cfg["routing_rules"]

    if "host" in allowed_top:
        new_cfg["host"] = new_host
    if "port" in allowed_top:
        new_cfg["port"] = new_port
    if "allow_private_network" in allowed_top:
        new_cfg["allow_private_network"] = allow_priv
    if "allowed_origins" in allowed_top:
        new_cfg["allowed_origins"] = new_origins
    if "protocol_compat_mode" in allowed_top:
        new_cfg["protocol_compat_mode"] = new_compat
    elif "compat_mode" in allowed_top:
        new_cfg["compat_mode"] = new_compat
    if "strip_unrepresentable_controls" in allowed_top:
        if "strip_unrepresentable_controls" in data:
            if not isinstance(data["strip_unrepresentable_controls"], bool):
                raise Fault(400, "strip_unrepresentable_controls 须为布尔值")
            new_cfg["strip_unrepresentable_controls"] = data["strip_unrepresentable_controls"]
        elif "strip_unrepresentable_controls" in old_cfg:
            new_cfg["strip_unrepresentable_controls"] = bool(old_cfg["strip_unrepresentable_controls"])

    rotating = bool(was_running and old_master_key and effective_master_key != old_master_key)
    if rotating and ((new_host, new_port) != (old_host, old_port) or _has_local_code(new_cfg)):
        raise Fault(409, "轮换主密钥前请先停止网关或单独完成监听地址和本机插件调整")
    previous = _save_profile(
        state, new_cfg, updated_secrets,
        {
            "host": new_host,
            "port": new_port,
            "allow_private_network": allow_priv,
            "allowed_origins": new_origins,
            "protocol_compat_mode": new_compat,
        },
    )

    return _apply_saved_config(
        server, environ, new_cfg, old_host=old_host, old_port=old_port, old_master_key=old_master_key,
        new_host=new_host, new_port=new_port, was_running=was_running, was_managed=was_managed,
        auto_restart=bool(data.get("auto_restart", False)), rotation_backup=previous if rotating else None,
    )


_RELOAD_BUSY = "网关忙碌或当前进程不支持热重载，仍沿用先前配置。请稍后重试热重载，或重启网关。"


def _has_local_code(cfg):
    return any(p == "external" or (isinstance(p, dict) and p.get("type") == "external"
               and p.get("enabled") is not False) for p in cfg.get("plugins", []))


def _apply_saved_config(server, environ, cfg, *, old_host, old_port, old_master_key, new_host, new_port,
                        was_running, was_managed=False, auto_restart=False, rotation_backup=None):
    state = server.state
    host_or_port_changed = (new_host != old_host) or (new_port != old_port)
    reloaded = False
    restarted = False
    restart_required = False
    reload_error = None

    if was_running and _has_local_code(cfg):
        reload_error = "存在手工安装的本机插件，请核对后手动热重载或重启网关。"
        restart_required = host_or_port_changed
    elif was_running:
        if host_or_port_changed:
            if auto_restart and was_managed:
                stop_managed_for_state(state)
                start_gateway(server, {"host": new_host, "port": new_port}, environ=environ)
                restarted = True
            else:
                restart_required = True
        else:
            _, _, new_master_key, _ = gateway_settings_full(state, environ=environ, server=server)
            reload_key = old_master_key or new_master_key
            mask_keys = [k for k in (old_master_key, new_master_key) if k]
            if reload_key:
                try:
                    _gateway_request(old_port, reload_key, "POST", "/v1/gateway/reload", payload={}, host=old_host)
                    reloaded = True
                except _GatewayHTTPError as exc:
                    if exc.status == 409:
                        if rotation_backup is not None:
                            gateway_profiles.restore(rotation_backup)
                            raise Fault(409, "网关忙碌，主密钥未轮换。请等待空闲后重试") from None
                        reload_error = _RELOAD_BUSY
                    elif exc.status == 401 and new_master_key and new_master_key != reload_key:
                        try:
                            _gateway_request(
                                old_port, new_master_key, "POST", "/v1/gateway/reload", payload={}, host=old_host
                            )
                            reloaded = True
                        except (_GatewayUnavailable, _GatewayHTTPError) as retry_exc:
                            reload_error = sanitize_payload(str(retry_exc), mask_keys)
                    else:
                        reload_error = sanitize_payload(str(exc), mask_keys)
                except _GatewayUnavailable as exc:
                    reload_error = sanitize_payload(str(exc), mask_keys)

    if reload_error and rotation_backup is not None:
        restart_required = True
        reload_error = "已保存新主密钥，但无法确认运行实例已切换。请重启网关。"
    server.gateway_pending_reload = bool(reload_error or restart_required)
    out = get_config(server, environ=environ)
    out["reloaded"] = reloaded
    out["restart_required"] = restart_required or out["restart_required"]
    out["restarted"] = restarted
    if reload_error:
        out["reload_error"] = reload_error
    return out


# ---------------------------------------------------------------------------
# Multi-Key management proxy (desk/gateway_keys.py)
# ---------------------------------------------------------------------------

def _get_key_store(state):
    config = _read_gateway_json(state) or {}
    if config.get("keys_path") not in (None, "keys.json", "./keys.json"):
        raise Fault(409, "网关已指定自定义密钥库，请在本机管理独立网关密钥")
    try:
        from .gateway_keys import GatewayKeyStore
    except ImportError:
        raise Fault(503, "多密钥管理模块 desk.gateway_keys 尚未就绪") from None
    ensure_private_dir(_profile_dir(state), parents=True, exist_ok=True)
    return GatewayKeyStore(_keys_path(state))


def _validate_key_fields(data: dict, *, partial: bool = False) -> dict:
    if not isinstance(data, dict):
        raise Fault(400, "密钥参数须为 JSON 对象")
    allowed = {"label", "agent_id", "allowed_aliases", "rpm_limit", "daily_token_limit", "enabled"}
    unknown = set(data) - allowed
    if unknown:
        raise Fault(400, f"密钥参数包含未知字段：{', '.join(sorted(unknown))}")

    out: dict = {}
    if "label" in data or not partial:
        label = data.get("label")
        if not isinstance(label, str) or not label.strip() or len(label.strip()) > 80:
            raise Fault(400, "label 须为 1-80 字符的非空字符串")
        out["label"] = label.strip()

    if "agent_id" in data or not partial:
        agent_id = data.get("agent_id")
        if not isinstance(agent_id, str) or not AGENT_ID_RE.fullmatch(agent_id.strip()):
            raise Fault(400, "agent_id 格式无效（仅允许字母、数字、点、横线与下划线）")
        out["agent_id"] = agent_id.strip()

    if "allowed_aliases" in data:
        aliases = data["allowed_aliases"]
        if aliases is None:
            out["allowed_aliases"] = None
        elif isinstance(aliases, list):
            cleaned_aliases = []
            for a in aliases:
                if not isinstance(a, str) or not ALIAS_PATTERN_RE.fullmatch(a.strip()):
                    raise Fault(400, f"allowed_aliases 包含无效模型别名：{a}")
                cleaned_aliases.append(a.strip())
            out["allowed_aliases"] = cleaned_aliases
        else:
            raise Fault(400, "allowed_aliases 须为字符串数组或 null")

    if "rpm_limit" in data:
        rpm = data["rpm_limit"]
        if rpm is None:
            out["rpm_limit"] = None
        elif type(rpm) is int and rpm >= 1:
            out["rpm_limit"] = rpm
        else:
            raise Fault(400, "rpm_limit 须为正整数或 null")

    if "daily_token_limit" in data:
        dtl = data["daily_token_limit"]
        if dtl is None:
            out["daily_token_limit"] = None
        elif type(dtl) is int and dtl >= 1:
            out["daily_token_limit"] = dtl
        else:
            raise Fault(400, "daily_token_limit 须为正整数或 null")

    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise Fault(400, "enabled 须为布尔值")
        out["enabled"] = data["enabled"]

    return out


def handle_keys(server, method: str, path: str, data, environ=None) -> dict:
    state = Path(server.state)
    store = _get_key_store(state)

    if path == "/api/gateway/keys":
        if method == "GET":
            _, _, master_key, _ = gateway_settings_full(state, environ=environ, server=server)
            keys = store.list_keys()
            return {
                "ok": True,
                "master_key_configured": bool(master_key),
                "master_key_hint": _mask_secret_hint(master_key),
                "keys": sanitize_payload(keys),
            }
        if method == "POST":
            fields = _validate_key_fields(data, partial=False)
            try:
                meta, plaintext = store.create_key(
                    label=fields["label"],
                    agent_id=fields["agent_id"],
                    allowed_aliases=fields.get("allowed_aliases"),
                    rpm_limit=fields.get("rpm_limit"),
                    daily_token_limit=fields.get("daily_token_limit"),
                )
            except ValueError as exc:
                raise Fault(400, str(exc)) from None
            return {
                "ok": True,
                "key": sanitize_payload(meta),
                "plaintext_key": plaintext,
            }
        raise Fault(405, "该密钥接口仅支持 GET / POST")

    key_id = path.removeprefix("/api/gateway/keys/").strip()
    if not KEY_ID_RE.fullmatch(key_id):
        raise Fault(400, "无效的密钥 ID")

    if method == "PATCH":
        patch_fields = _validate_key_fields(data, partial=True)
        if not patch_fields:
            raise Fault(400, "请提供至少一个待更新字段")
        try:
            updated = store.update_key(key_id, patch_fields)
        except KeyError:
            raise Fault(404, f"找不到密钥：{key_id}") from None
        except ValueError as exc:
            raise Fault(400, str(exc)) from None
        return {"ok": True, "key": sanitize_payload(updated)}

    if method == "DELETE":
        try:
            revoked = store.revoke_key(key_id)
        except KeyError:
            raise Fault(404, f"找不到密钥：{key_id}") from None
        except ValueError as exc:
            raise Fault(400, str(exc)) from None
        return {"ok": True, "revoked": True, "key": sanitize_payload(revoked)}

    raise Fault(405, "单个密钥接口仅支持 PATCH / DELETE")


# ---------------------------------------------------------------------------
# Connectivity probe: POST /api/gateway/test
# ---------------------------------------------------------------------------

def _extract_preview(protocol: str, payload) -> str:
    if not isinstance(payload, dict):
        return ""
    if protocol in {"openai", "chat"}:
        choices = payload.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"][:200]
    if protocol == "responses":
        if isinstance(payload.get("output_text"), str):
            return payload["output_text"][:200]
        output = payload.get("output")
        if isinstance(output, list):
            for item in output:
                if isinstance(item, dict) and isinstance(item.get("content"), list):
                    for part in item["content"]:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            return part["text"][:200]
    if protocol in {"anthropic", "messages"}:
        content = payload.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    return part["text"][:200]
    if protocol == "gemini":
        cands = payload.get("candidates")
        if isinstance(cands, list) and cands and isinstance(cands[0], dict):
            parts = (cands[0].get("content") or {}).get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        return part["text"][:200]
    return ""


def post_test(server, data, environ=None) -> dict:
    """Send a real lightweight probe (/v1/models or /v1beta/models, plus optional minimal message)."""
    from .gateway_changes import contains_credential

    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise Fault(400, "连通测试参数须为 JSON 对象")
    unknown = set(data) - {"alias", "model", "protocol", "send_message"}
    if unknown:
        raise Fault(400, f"连通测试包含未知字段：{', '.join(sorted(unknown))}")

    raw_alias = data.get("alias") or data.get("model")
    alias = None
    if raw_alias is not None:
        if not isinstance(raw_alias, str) or not MODELS.fullmatch(raw_alias.strip()):
            raise Fault(400, "模型别名 alias 格式无效")
        alias = raw_alias.strip()

    raw_proto = str(data.get("protocol") or "openai").strip().lower()
    if raw_proto not in {"openai", "chat", "responses", "anthropic", "messages", "gemini"}:
        raise Fault(400, "protocol 仅支持 openai / chat / responses / anthropic / messages / gemini")

    send_message = data.get("send_message", False)
    if type(send_message) is not bool:
        raise Fault(400, "发送最小测试消息需要明确选择")
    if send_message and getattr(server, "gateway_pending_reload", False):
        raise Fault(409, "网关仍在使用旧配置，请先完成热重载或重启，再发送测试消息")

    host, port, key, _ = gateway_settings_full(server.state, environ=environ, server=server)
    secret_values = [key, *_upstream_keys(server.state, environ)]
    if contains_credential(alias, secret_values):
        raise Fault(400, "路由名疑似包含凭据，请在本机修正后重试")
    if not key:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": 0.0,
            "stripped_fields": [],
            "error": "本地模型网关尚未配置密钥，请先初始化网关",
            "preview": "",
            "protocol": raw_proto,
            "alias": alias,
        }

    started = time.monotonic()
    models_path = "/v1beta/models" if raw_proto == "gemini" else "/v1/models"
    try:
        status_code, resp_headers, models_body = _gateway_request_raw(
            port, key, "GET", models_path, timeout=5.0, host=host
        )
    except _GatewayUnavailable as exc:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            "stripped_fields": [],
            "error": f"无法连接本地模型网关 ({host}:{port})：{exc}",
            "preview": "",
            "protocol": raw_proto,
            "alias": alias,
        }
    except _GatewayHTTPError as exc:
        return {
            "ok": False,
            "status_code": exc.status,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            "stripped_fields": [],
            "error": sanitize_payload(f"模型列表探测失败 (HTTP {exc.status})", [key]),
            "preview": "",
            "protocol": raw_proto,
            "alias": alias,
        }

    # Parse available aliases from models list
    available: list[str] = []
    if raw_proto == "gemini" and isinstance(models_body, dict) and isinstance(models_body.get("models"), list):
        for item in models_body["models"]:
            if isinstance(item, dict):
                name = str(item.get("displayName") or item.get("name") or "")
                if name.startswith("models/"):
                    name = name[len("models/"):]
                if name:
                    available.append(name)
    elif isinstance(models_body, dict) and isinstance(models_body.get("data"), list):
        for item in models_body["data"]:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                available.append(item["id"])

    available = [a for a in available if not contains_credential(a, secret_values)]
    stripped_hdr = sanitize_payload(resp_headers.get("x-avalon-stripped-fields", ""), secret_values)
    stripped = [s.strip() for s in stripped_hdr.split(",") if s.strip()]

    target_alias = alias or (available[0] if available else None)
    alias_found = (target_alias in available) if target_alias else bool(available)

    if not send_message:
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        if alias and not alias_found:
            return {
                "ok": False,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "stripped_fields": stripped,
                "error": f"网关在线，但未找到路由别名 {alias}（可用：{', '.join(available) or '无'}）",
                "preview": "",
                "protocol": raw_proto,
                "alias": alias,
                "models_count": len(available),
                "alias_found": False,
            }
        return {
            "ok": True,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "stripped_fields": stripped,
            "error": None,
            "preview": f"已连通本地模型网关，检测到 {len(available)} 条路由"
                       + (f"（{', '.join(available[:6])}）" if available else ""),
            "protocol": raw_proto,
            "alias": target_alias,
            "models_count": len(available),
            "alias_found": alias_found,
        }

    if not target_alias or not alias_found:
        return {
            "ok": False,
            "status_code": status_code,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            "stripped_fields": stripped,
            "error": "未找到可用的模型别名，请先检查网关与所选路由",
            "preview": "",
            "protocol": raw_proto,
            "alias": None,
        }

    extra_headers = {}
    if raw_proto in {"openai", "chat"}:
        probe_path = "/v1/chat/completions"
        probe_payload = {
            "model": target_alias,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 8,
            "stream": False,
        }
    elif raw_proto == "responses":
        probe_path = "/v1/responses"
        probe_payload = {
            "model": target_alias,
            "input": "ping",
            "max_output_tokens": 16,
            "stream": False,
        }
    elif raw_proto in {"anthropic", "messages"}:
        probe_path = "/v1/messages"
        probe_payload = {
            "model": target_alias,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 8,
            "stream": False,
        }
        extra_headers["anthropic-version"] = "2023-06-01"
    else:
        probe_path = f"/v1beta/models/{parse.quote(target_alias, safe='')}:generateContent"
        probe_payload = {
            "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
            "generationConfig": {"maxOutputTokens": 8},
        }

    msg_started = time.monotonic()
    masks = secret_values
    try:
        m_status, m_headers, m_body = _gateway_request_raw(
            port, key, "POST", probe_path, payload=probe_payload, timeout=15.0, host=host, extra_headers=extra_headers
        )
    except _GatewayUnavailable as exc:
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": round((time.monotonic() - msg_started) * 1000.0, 1),
            "stripped_fields": stripped,
            "error": f"最小测试消息探测失败：{exc}",
            "preview": "",
            "protocol": raw_proto,
            "alias": target_alias,
        }
    except _GatewayHTTPError as exc:
        s_hdr = sanitize_payload(exc.headers.get("x-avalon-stripped-fields", ""), masks)
        s_list = [s.strip() for s in s_hdr.split(",") if s.strip()]
        # An upstream error page may include reflected credentials. Do not forward it.
        return {
            "ok": False,
            "status_code": exc.status,
            "latency_ms": round((time.monotonic() - msg_started) * 1000.0, 1),
            "stripped_fields": s_list,
            "error": f"测试消息返回 HTTP {exc.status}，请检查路由、协议、凭据与限流设置。",
            "preview": "",
            "protocol": raw_proto,
            "alias": target_alias,
        }

    s_hdr = sanitize_payload(m_headers.get("x-avalon-stripped-fields", ""), masks)
    s_list = [s.strip() for s in s_hdr.split(",") if s.strip()]
    clean_body = sanitize_payload(m_body, masks)
    preview = _extract_preview(raw_proto, clean_body)
    for secret in masks:
        if secret:
            preview = preview.replace(secret, "[REDACTED]")
    return {
        "ok": True,
        "status_code": m_status,
        "latency_ms": round((time.monotonic() - msg_started) * 1000.0, 1),
        "stripped_fields": s_list,
        "error": None,
        "preview": preview or "探测成功（HTTP 200）",
        "protocol": raw_proto,
        "alias": target_alias,
        "models_count": len(available),
        "alias_found": alias_found,
    }


# ---------------------------------------------------------------------------
# P1 On-device privacy model manager proxy (desk/privacy_models.py)
# ---------------------------------------------------------------------------

def _get_privacy_manager(state):
    try:
        from .privacy_models import PrivacyModelManager
    except ImportError:
        raise Fault(503, "端侧脱敏模型管理模块 desk.privacy_models 尚未就绪") from None
    key = _state_key(state)
    with _PRIVACY_LOCK:
        mgr = _PRIVACY_MANAGERS.get(key)
        if mgr is None:
            mgr = PrivacyModelManager(Path(state))
            _PRIVACY_MANAGERS[key] = mgr
        return mgr


def _validate_privacy_hf_endpoint(raw_endpoint: str) -> str:
    """Strictly allowlist official HTTPS HuggingFace download origins to prevent SSRF."""
    if not isinstance(raw_endpoint, str) or not raw_endpoint.strip():
        raise Fault(400, "hf_endpoint 须为有效的白名单 HTTPS 地址")
    cleaned = raw_endpoint.strip()
    if "\\" in cleaned or any(ord(c) <= 32 for c in cleaned):
        raise Fault(400, "hf_endpoint 包含非法字符")
    parsed = _safe_urlsplit(
        cleaned,
        error_msg="hf_endpoint 仅允许官方白名单地址：https://huggingface.co 或 https://hf-mirror.com",
    )
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme.lower() != "https"
        or host not in ALLOWED_HF_HOSTS
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise Fault(400, "hf_endpoint 仅允许官方白名单地址：https://huggingface.co 或 https://hf-mirror.com")
    return f"https://{host}"


def handle_privacy_models(server, method: str, path: str, data) -> dict:
    mgr = _get_privacy_manager(server.state)

    if path == "/api/gateway/privacy/models":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询端侧脱敏模型状态")
        status = mgr.get_status() if hasattr(mgr, "get_status") else {}
        models = mgr.list_models() if hasattr(mgr, "list_models") else status.get("models", [])
        out = dict(status) if isinstance(status, dict) else {}
        out["ok"] = True
        out["models"] = models
        return sanitize_payload(out)

    if path == "/api/gateway/privacy/models/download":
        if method != "POST":
            raise Fault(405, "仅支持 POST 触发端侧脱敏模型下载")
        if not isinstance(data, dict):
            raise Fault(400, "下载参数须为 JSON 对象")
        unknown = set(data) - {"model_id", "hf_endpoint"}
        if unknown:
            raise Fault(400, f"下载参数包含未知字段：{', '.join(sorted(unknown))}")
        model_id = data.get("model_id")
        if not isinstance(model_id, str) or not PRIVACY_MODEL_ID_RE.fullmatch(model_id.strip()):
            raise Fault(400, "缺少有效的 model_id")
        hf_endpoint = data.get("hf_endpoint")
        safe_endpoint = None
        if hf_endpoint is not None:
            if not isinstance(hf_endpoint, str):
                raise Fault(400, "hf_endpoint 须为字符串")
            if hf_endpoint.strip():
                safe_endpoint = _validate_privacy_hf_endpoint(hf_endpoint)
        try:
            if safe_endpoint:
                res = mgr.start_download(model_id.strip(), hf_endpoint=safe_endpoint)
            else:
                res = mgr.start_download(model_id.strip())
        except KeyError:
            raise Fault(404, f"未知的端侧脱敏模型：{model_id}") from None
        except ValueError as exc:
            raise Fault(400, str(exc)) from None
        if isinstance(res, dict):
            return sanitize_payload({"ok": True, **res})
        return {"ok": True, "model_id": model_id.strip(), "status": str(res)}

    if path.startswith("/api/gateway/privacy/models/"):
        if method != "DELETE":
            raise Fault(405, "删除端侧脱敏模型仅支持 DELETE")
        model_id = path.removeprefix("/api/gateway/privacy/models/").strip()
        if not PRIVACY_MODEL_ID_RE.fullmatch(model_id):
            raise Fault(400, "无效的 model_id")
        try:
            res = mgr.delete_model(model_id)
        except KeyError:
            raise Fault(404, f"未知的端侧脱敏模型：{model_id}") from None
        except ValueError as exc:
            raise Fault(400, str(exc)) from None
        if isinstance(res, dict):
            return sanitize_payload({"ok": True, "deleted": True, "model_id": model_id, **res})
        return {"ok": True, "deleted": True, "model_id": model_id}

    raise Fault(404, "找不到该端侧脱敏模型接口路径")


# ---------------------------------------------------------------------------
# Status / Usage / Unrest / Reload
# ---------------------------------------------------------------------------

def get_status(server, environ=None):
    out = _runtime_status(server, environ)
    if any(item["id"] == "avalon.whale" and item["enabled"] and not item["update"]
           for item in _public_catalog(server, environ)["items"]):
        out["whale_enabled"] = True
    return out


def _runtime_status(server, environ):
    host, port, key, configured = gateway_settings_full(server.state, environ=environ, server=server)
    managed_running, _, _, _ = _managed_info(server.state)
    if not key:
        return fallback_payload(port=port, configured=False, host=host, managed_running=managed_running)
    try:
        raw = _gateway_request(port, key, "GET", "/v1/gateway/status", host=host)
    except _GatewayUnavailable:
        return fallback_payload(port=port, configured=True, host=host, managed_running=managed_running)
    except _GatewayHTTPError as exc:
        out = fallback_payload(port=port, configured=True, host=host, managed_running=managed_running)
        if exc.status in {401, 403}:
            out["auth_error"] = True
        return out
    clean = sanitize_payload(raw, [key, *_upstream_keys(server.state, environ)])
    if not isinstance(clean, dict) or clean.get("service") != "avalon-model-gateway":
        return fallback_payload(port=port, configured=True, host=host, managed_running=managed_running)
    result = fallback_payload(port=port, configured=True, host=host, managed_running=managed_running)
    result["running"] = True
    result["service"] = clean["service"]
    if isinstance(clean.get("allow_private_network"), bool):
        result["allow_private_network"] = clean["allow_private_network"]
    if isinstance(clean.get("protocol_compat_mode"), str):
        result["protocol_compat_mode"] = clean["protocol_compat_mode"]
    if isinstance(clean.get("strip_unrepresentable_controls"), bool):
        result["strip_unrepresentable_controls"] = clean["strip_unrepresentable_controls"]
    if isinstance(clean.get("routes"), dict):
        result["routes"] = clean["routes"]
    if isinstance(clean.get("route_groups"), dict):
        from .gateway_changes import contains_credential

        if not contains_credential(clean["route_groups"], [key, *_upstream_keys(server.state, environ)]):
            result["route_groups"] = clean["route_groups"]
            if isinstance(clean.get("group_decisions"), list):
                from .route_groups import public_decisions
                result["group_decisions"] = public_decisions(clean["group_decisions"], result["route_groups"])
    if isinstance(clean.get("failovers"), int) and not isinstance(clean.get("failovers"), bool):
        result["failovers"] = clean["failovers"]
    if isinstance(clean.get("plugins"), list):
        result["plugins"] = clean["plugins"]
    result["masking"] = _extract_masking(clean)
    result["usage_summary"] = _normalize_usage_summary(clean.get("usage_summary") or clean.get("summary"))
    if isinstance(clean.get("recent"), list):
        result["recent"] = clean["recent"]
    return result


def get_usage(server, query="", environ=None):
    host, port, key, configured = gateway_settings_full(server.state, environ=environ, server=server)
    managed_running, _, _, _ = _managed_info(server.state)
    if not key:
        return fallback_payload(port=port, configured=False, host=host, managed_running=managed_running)
    params = parse.parse_qs(query, keep_blank_values=False)
    forwarded = {}
    for field in ("limit", "alias", "model", "agent", "include_probes"):
        if params.get(field):
            forwarded[field] = params[field][0][:128]
    qs = ("?" + parse.urlencode(forwarded)) if forwarded else ""
    try:
        raw = _gateway_request(port, key, "GET", "/v1/gateway/usage" + qs, host=host)
    except _GatewayUnavailable:
        return fallback_payload(port=port, configured=True, host=host, managed_running=managed_running)
    except _GatewayHTTPError as exc:
        if exc.status == 404:
            return get_status(server, environ=environ)
        out = fallback_payload(port=port, configured=True, host=host, managed_running=managed_running)
        if exc.status in {401, 403}:
            out["auth_error"] = True
        return out
    clean = sanitize_payload(raw, [key, *_upstream_keys(server.state, environ)])
    if not isinstance(clean, dict):
        return fallback_payload(port=port, configured=True, host=host, managed_running=managed_running)
    result = fallback_payload(port=port, configured=True, host=host, managed_running=managed_running)
    result["running"] = True
    summary_src = clean.get("usage_summary") or clean.get("summary") or clean
    result["usage_summary"] = _normalize_usage_summary(summary_src)
    result["summary"] = dict(result["usage_summary"])
    if isinstance(clean.get("recent"), list):
        result["recent"] = clean["recent"]
    for extra in ("by_alias", "by_model", "by_agent", "breakdown"):
        if extra in clean:
            result[extra] = clean[extra]
    return result


def post_unrest(server, data, environ=None):
    if not isinstance(data, dict) or data.keys() - {"all", "alias", "upstream_index"}:
        raise Fault(400, "解除冷却仅允许 all、alias 与 upstream_index 字段")
    if data.get("all") is True:
        payload = {"all": True}
    else:
        alias = data.get("alias")
        if not isinstance(alias, str) or not MODELS.fullmatch(alias):
            raise Fault(400, "请指定 all=true 或有效的模型别名 alias")
        payload = {"alias": alias}
        if "upstream_index" in data and data["upstream_index"] is not None:
            idx = data["upstream_index"]
            if type(idx) is not int or idx < 0:
                raise Fault(400, "upstream_index 须为非负整数")
            payload["upstream_index"] = idx
    host, port, key, _ = gateway_settings_full(server.state, environ=environ, server=server)
    if not key:
        raise Fault(503, "本地模型网关尚未配置，请先初始化或设置 RELAYDESK_MODEL_KEY 并启动网关")
    try:
        raw = _gateway_request(port, key, "POST", "/v1/gateway/unrest", payload=payload, host=host)
    except _GatewayUnavailable:
        raise Fault(503, "本地模型网关未运行，无法解除冷却") from None
    except _GatewayHTTPError as exc:
        raise Fault(exc.status, f"模型网关解除冷却失败（HTTP {exc.status}）") from None
    return sanitize_payload(raw, [key, *_upstream_keys(server.state, environ)])


def post_reload(server, data, environ=None):
    if not isinstance(data, dict) or data:
        raise Fault(400, "热重载请求不需要额外参数")
    host, port, key, _ = gateway_settings_full(server.state, environ=environ, server=server)
    if not key:
        raise Fault(503, "本地模型网关尚未配置，请先初始化或设置 RELAYDESK_MODEL_KEY 并启动网关")
    try:
        raw = _gateway_request(port, key, "POST", "/v1/gateway/reload", payload={}, host=host)
    except _GatewayUnavailable:
        raise Fault(503, "本地模型网关未运行，无法执行热重载") from None
    except _GatewayHTTPError as exc:
        if exc.status == 409:
            raise Fault(409, _RELOAD_BUSY) from None
        raise Fault(exc.status, f"模型网关热重载失败（HTTP {exc.status}）") from None
    server.gateway_pending_reload = False
    return sanitize_payload(raw, [key, *_upstream_keys(server.state, environ)])


# ---------------------------------------------------------------------------
# Multi-platform snippets (PowerShell & POSIX, dynamic alias, CLI / IDE / SDK)
# ---------------------------------------------------------------------------

def _normalize_platform(raw: str | None) -> str:
    if not raw:
        return "posix"
    val = raw.strip().lower()
    if val in {"powershell", "pwsh", "ps", "windows", "win"}:
        return "powershell"
    if val in {"posix", "bash", "sh", "zsh", "linux", "macos", "unix"}:
        return "posix"
    raise Fault(400, "platform 仅支持 powershell 或 posix")


def _build_platform_snippets(*, alias: str, host: str, port: int, platform: str) -> tuple[dict[str, str], list[dict]]:
    ep = endpoints_for(host, port)
    base = ep["anthropic"]
    openai_url = ep["openai"]
    gemini_url = ep["gemini"]
    quoted_alias = json.dumps(alias)
    is_ps = platform == "powershell"

    # CLI Agents
    if is_ps:
        claude_snip = (
            f'$env:ANTHROPIC_BASE_URL = "{base}"\n'
            '$env:ANTHROPIC_AUTH_TOKEN = $env:RELAYDESK_MODEL_KEY\n'
            'Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue\n'
            f'$env:ANTHROPIC_DEFAULT_HAIKU_MODEL = {quoted_alias}\n'
            f'$env:ANTHROPIC_DEFAULT_SONNET_MODEL = {quoted_alias}\n'
            f'$env:ANTHROPIC_DEFAULT_OPUS_MODEL = {quoted_alias}\n'
            f'claude --model {quoted_alias}\n'
        )
    else:
        claude_snip = model_config.snippet("claude", alias, port)
        if base != f"http://127.0.0.1:{port}":
            claude_snip = claude_snip.replace(f"http://127.0.0.1:{port}", base)

    codex_snip = (
        'model_provider = "relaydesk"\n'
        f"model = {quoted_alias}\n\n"
        "[model_providers.relaydesk]\n"
        'name = "Avalon Gateway"\n'
        f'base_url = "{openai_url}"\n'
        'env_key = "RELAYDESK_MODEL_KEY"\n'
        'wire_api = "responses"\n'
        "supports_websockets = false\n"
    )

    opencode_snip = json.dumps(
        {
            "provider": {
                "avalon": {
                    "name": "Avalon Gateway",
                    "options": {
                        "baseURL": openai_url,
                        "apiKey": "{env:RELAYDESK_MODEL_KEY}",
                    },
                    "models": {alias: {"name": alias}},
                }
            }
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"

    hermes_snip = (
        "model_aliases:\n"
        "  relaydesk:\n"
        "    provider: custom\n"
        f"    model: {quoted_alias}\n"
        f'    base_url: "{openai_url}"\n'
        "    key_env: RELAYDESK_MODEL_KEY\n"
    )

    # IDE Extensions (accurate UI configuration guides; never fake mcp.json keys)
    cursor_snip = (
        "# Cursor -> Settings -> Models -> OpenAI API Key / Override OpenAI Base URL\n"
        f"Base URL:   {openai_url}\n"
        "API Key:    <网关主密钥或为 Cursor 单独签发的 avk_* 密钥>\n"
        f"Model Name: {alias}\n"
        "# 提示：在 Cursor 中开启 Override OpenAI Base URL 并添加自定义模型别名即可。\n"
    )
    cline_snip = (
        "# Cline (VS Code) -> Settings -> API Provider: OpenAI Compatible\n"
        f"Base URL: {openai_url}\n"
        "API Key:  <网关主密钥或为 Cline 单独签发的 avk_* 密钥>\n"
        f"Model ID: {alias}\n"
        f"# 如需 Anthropic 原生协议：选择 Anthropic 并填 Custom Base URL = {base}\n"
    )
    roo_snip = (
        "# Roo Code (VS Code) -> Providers -> API Provider: OpenAI Compatible\n"
        f"Base URL: {openai_url}\n"
        "API Key:  <网关主密钥或为 Roo Code 单独签发的 avk_* 密钥>\n"
        f"Model:    {alias}\n"
    )
    windsurf_snip = (
        "# Windsurf -> Settings -> Custom OpenAI-Compatible Provider\n"
        f"Base URL: {openai_url}\n"
        "API Key:  <网关主密钥或为 Windsurf 单独签发的 avk_* 密钥>\n"
        f"Model:    {alias}\n"
    )

    # SDK / curl
    if is_ps:
        openai_snip = (
            f'$env:OPENAI_BASE_URL = "{openai_url}"\n'
            '$env:OPENAI_API_KEY = $env:RELAYDESK_MODEL_KEY\n'
            f'$env:OPENAI_MODEL = {quoted_alias}\n'
        )
        anthropic_snip = (
            f'$env:ANTHROPIC_BASE_URL = "{base}"\n'
            '$env:ANTHROPIC_API_KEY = $env:RELAYDESK_MODEL_KEY\n'
            f'$env:ANTHROPIC_MODEL = {quoted_alias}\n'
        )
        gemini_snip = (
            f'$env:GOOGLE_GEMINI_BASE_URL = "{gemini_url}"\n'
            '$env:GEMINI_API_KEY = $env:RELAYDESK_MODEL_KEY\n'
            f'$env:GEMINI_MODEL = {quoted_alias}\n'
        )
        curl_snip = (
            "$headers = @{\n"
            '  "Authorization" = "Bearer $env:RELAYDESK_MODEL_KEY"\n'
            '  "Content-Type"  = "application/json"\n'
            "}\n"
            "$body = @{\n"
            f'  model = {quoted_alias}\n'
            '  messages = @(@{ role = "user"; content = "Hello from Avalon" })\n'
            "} | ConvertTo-Json -Depth 5\n"
            f'Invoke-RestMethod -Method Post -Uri "{openai_url}/chat/completions" -Headers $headers -Body $body\n'
        )
    else:
        openai_snip = (
            f"export OPENAI_BASE_URL='{openai_url}'\n"
            'export OPENAI_API_KEY="${RELAYDESK_MODEL_KEY:?set the local model gateway key}"\n'
            f"export OPENAI_MODEL='{alias}'\n"
        )
        anthropic_snip = (
            f"export ANTHROPIC_BASE_URL='{base}'\n"
            'export ANTHROPIC_API_KEY="${RELAYDESK_MODEL_KEY:?set the local model gateway key}"\n'
            f"export ANTHROPIC_MODEL='{alias}'\n"
        )
        gemini_snip = (
            f"export GOOGLE_GEMINI_BASE_URL='{gemini_url}'\n"
            'export GEMINI_API_KEY="${RELAYDESK_MODEL_KEY:?set the local model gateway key}"\n'
            f"export GEMINI_MODEL='{alias}'\n"
        )
        curl_snip = (
            f"curl -sS '{openai_url}/chat/completions' \\\n"
            '  -H "Authorization: Bearer ${RELAYDESK_MODEL_KEY:?set the local model gateway key}" \\\n'
            '  -H "Content-Type: application/json" \\\n'
            f"""  -d '{{"model": {quoted_alias}, "messages": [{{"role": "user", "content": "Hello from Avalon"}}]}}'\n"""
        )

    langchain_snip = (
        "import os\n"
        "from langchain_openai import ChatOpenAI\n\n"
        "llm = ChatOpenAI(\n"
        f'    base_url="{openai_url}",\n'
        '    api_key=os.environ["RELAYDESK_MODEL_KEY"],\n'
        f"    model={quoted_alias},\n"
        ")\n"
    )

    clients = {
        "claude": claude_snip,
        "codex": codex_snip,
        "opencode": opencode_snip,
        "hermes": hermes_snip,
        "cursor": cursor_snip,
        "cline": cline_snip,
        "roo_code": roo_snip,
        "windsurf": windsurf_snip,
        "openai": openai_snip,
        "anthropic": anthropic_snip,
        "gemini": gemini_snip,
        "langchain": langchain_snip,
        "curl": curl_snip,
    }

    groups = [
        {
            "id": "cli",
            "title": "CLI Agent",
            "items": [
                {"id": "claude", "label": "Claude Code", "protocol": "anthropic", "format": "shell", "hint": "按会话临时注入 Anthropic 网关入口，不持久化明文密钥。", "snippet": claude_snip},
                {"id": "codex", "label": "Codex CLI", "protocol": "openai", "format": "toml", "hint": "写入 ~/.codex/config.toml，通过 RELAYDESK_MODEL_KEY 环境变量认证。", "snippet": codex_snip},
                {"id": "opencode", "label": "OpenCode", "protocol": "openai", "format": "json", "hint": "写入 ~/.config/opencode/opencode.json 的 provider.avalon 节。", "snippet": opencode_snip},
                {"id": "hermes", "label": "Hermes Agent", "protocol": "openai", "format": "yaml", "hint": "添加到 ~/.hermes/config.yaml 的 model_aliases 节。", "snippet": hermes_snip},
            ],
        },
        {
            "id": "ide",
            "title": "IDE 扩展",
            "items": [
                {"id": "cursor", "label": "Cursor", "protocol": "openai", "format": "guide", "hint": "在 Cursor Settings -> Models 中填入 Base URL、密钥与模型别名。", "snippet": cursor_snip},
                {"id": "cline", "label": "Cline", "protocol": "openai", "format": "guide", "hint": "在 Cline 设置中选择 OpenAI Compatible 或 Anthropic 自定义端点。", "snippet": cline_snip},
                {"id": "roo_code", "label": "Roo Code", "protocol": "openai", "format": "guide", "hint": "在 Roo Code Providers 中选择 OpenAI Compatible 填入下方参数。", "snippet": roo_snip},
                {"id": "windsurf", "label": "Windsurf", "protocol": "openai", "format": "guide", "hint": "在 Windsurf 自定义 OpenAI 兼容模型提供商中填入下方参数。", "snippet": windsurf_snip},
            ],
        },
        {
            "id": "sdk",
            "title": "SDK / curl",
            "items": [
                {"id": "openai", "label": "OpenAI SDK / Env", "protocol": "openai", "format": "shell", "hint": "适用于 OpenAI 官方 Python/Node SDK 及任意 OpenAI 兼容客户端。", "snippet": openai_snip},
                {"id": "anthropic", "label": "Anthropic SDK / Env", "protocol": "anthropic", "format": "shell", "hint": "适用于 Anthropic Messages 原生 SDK。", "snippet": anthropic_snip},
                {"id": "gemini", "label": "Google Gemini SDK / Env", "protocol": "gemini", "format": "shell", "hint": "接入本地模型网关 /v1beta 原生 Gemini 协议翻译。", "snippet": gemini_snip},
                {"id": "langchain", "label": "LangChain (Python)", "protocol": "openai", "format": "python", "hint": "通过 langchain_openai.ChatOpenAI 接入本地模型网关。", "snippet": langchain_snip},
                {"id": "curl", "label": "PowerShell / curl" if is_ps else "curl", "protocol": "openai", "format": "shell", "hint": "直接向本地模型网关发起最小 Chat Completions 请求。", "snippet": curl_snip},
            ],
        },
    ]
    return clients, groups


def get_snippets(server, query="", environ=None):
    """Return zero-secret client configuration snippets for models and MCP HTTP."""
    from .gateway_changes import contains_credential

    default_host, default_port, key, _ = gateway_settings_full(server.state, environ=environ, server=server)
    credentials = [key, *_upstream_keys(server.state, environ)]
    params = parse.parse_qs(query, keep_blank_values=False)

    aliases = [a for a in configured_aliases(server.state) if not contains_credential(a, credentials)]
    fallback_alias = aliases[0] if aliases else DEFAULT_MODEL

    raw_model = (params.get("alias") or params.get("model") or [fallback_alias])[0].strip()
    if not MODELS.fullmatch(raw_model) or contains_credential(raw_model, credentials):
        raise Fault(400, "模型别名格式无效")
    model = raw_model

    platform = _normalize_platform((params.get("platform") or [None])[0])

    raw_port = (params.get("port") or [None])[0]
    if raw_port is not None:
        port = _parse_port(raw_port, default=0)
        if not port:
            raise Fault(400, "port 须为 1 至 65535 的整数")
    else:
        port = default_port

    raw_mcp_port = (params.get("mcp_port") or [None])[0]
    if raw_mcp_port is not None:
        mcp_port = _parse_port(raw_mcp_port, default=0)
        if not mcp_port:
            raise Fault(400, "mcp_port 须为 1 至 65535 的整数")
    else:
        mcp_port = _parse_port(getattr(server, "mcp_http_port", None), default=DEFAULT_MCP_PORT)

    mcp_url = f"http://127.0.0.1:{mcp_port}/mcp"
    clients, groups = _build_platform_snippets(alias=model, host=default_host, port=port, platform=platform)
    template = model_config.pool_template()
    mcp_snippets = {
        "codex": handoff_mcp.client_config("codex", actor="backend", transport="http", mcp_url=mcp_url),
        "antigravity": handoff_mcp.client_config("antigravity", actor="antigravity", transport="http", mcp_url=mcp_url),
    }

    py_cmd = "python" if platform == "powershell" else "python3"
    available_aliases = list(dict.fromkeys([*aliases, model]))
    ep = endpoints_for(default_host, port)
    env = os.environ if environ is None else environ
    # MobileRelay.server_port belongs to the HTTPS listener. The supervisor
    # passes its local HTTP sibling's port separately for the MCP command.
    port_field = "local_relay_port" if getattr(server, "authority", "") else "server_port"
    relay_port = getattr(server, port_field, None)
    if type(relay_port) is not int or not 1 <= relay_port <= 65535:
        relay_port = _parse_port(env.get("RELAYDESK_PORT"), default=8765)

    return {
        "host": default_host,
        "port": port,
        "mcp_port": mcp_port,
        "alias": model,
        "model": model,
        "available_aliases": available_aliases,
        "platform": platform,
        "gateway_url": ep["anthropic"],
        "endpoints": ep,
        "mcp_url": mcp_url,
        "groups": groups,
        "clients": clients,
        "codex": clients["codex"],
        "claude": clients["claude"],
        "hermes": clients["hermes"],
        "openai": clients["openai"],
        "anthropic": clients["anthropic"],
        "gemini": clients["gemini"],
        "pool_template": template,
        "pool_template_json": json.dumps(template, ensure_ascii=False, indent=2),
        "mcp": mcp_snippets,
        "commands": {
            "init_profiles": f"{py_cmd} -m desk.model_config init --port {port}",
            "start_gateway": f"{py_cmd} -m desk.model_gateway --config .relay/model-profiles/gateway.json --port {port}",
            "start_mcp_http": f"{py_cmd} -m desk.handoff_mcp serve-http --relay-url http://127.0.0.1:{relay_port} --port {mcp_port}",
        },
    }


def get_providers(server, environ=None):
    """Return curated provider directory, Clean Mode state, and cached Ed25519 revocation status."""
    try:
        return model_presets.load_provider_catalog(server.state, environ=environ)
    except (OSError, ValueError) as exc:
        raise Fault(500, f"供应商目录加载失败：{exc}") from None


def post_prefs(server, data, environ=None):
    """Persist Clean Mode preference to .relay/gateway-prefs.json (strict allowlist; forbids config mutation)."""
    try:
        return model_presets.save_gateway_prefs(server.state, data)
    except ValueError as exc:
        raise Fault(400, f"网关偏好参数无效：{exc}") from None
    except OSError as exc:
        raise Fault(500, f"保存网关偏好失败：{exc}") from None


def post_providers_verify(server, data, environ=None):
    """Actively fetch and verify Ed25519-signed provider revocation list (zero silent safe fallback)."""
    if not isinstance(data, dict) or data:
        raise Fault(400, "吊销状态核验请求不需要额外参数")
    return model_presets.verify_and_update_revocations(server.state, environ=environ)


def handle(server, actor, method, path, data, query=""):
    """Dispatch owner-only /api/gateway/* requests."""
    server.store.check_access(actor)
    if server.worker_only or actor != server.store.owner_id:
        raise Fault(403, "模型网关控制台仅面向本机机主")

    if path.startswith("/api/gateway/fingerprint"):
        from . import gateway_fingerprint
        return gateway_fingerprint.handle(server, method, path, data)
    if path == "/api/gateway/status":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询网关状态")
        return get_status(server)
    if path == "/api/gateway/usage":
        if method != "GET":
            raise Fault(405, "仅支持 GET 查询网关用量")
        return get_usage(server, query)
    if path == "/api/gateway/snippets":
        if method != "GET":
            raise Fault(405, "仅支持 GET 获取客户端配置片段")
        return get_snippets(server, query)
    if path == "/api/gateway/providers":
        if method != "GET":
            raise Fault(405, "仅支持 GET 获取精选供应商目录")
        return get_providers(server)
    if path == "/api/gateway/prefs":
        if method != "POST":
            raise Fault(405, "仅支持 POST 保存网关偏好")
        return post_prefs(server, data)
    if path == "/api/gateway/providers/verify":
        if method != "POST":
            raise Fault(405, "仅支持 POST 核验供应商吊销清单")
        return post_providers_verify(server, data)
    if path == "/api/gateway/init":
        if method != "POST":
            raise Fault(405, "仅支持 POST 初始化本地模型网关")
        return post_init(server, data)
    if path == "/api/gateway/start":
        if method != "POST":
            raise Fault(405, "仅支持 POST 启动本地模型网关")
        return start_gateway(server, data)
    if path == "/api/gateway/stop":
        if method != "POST":
            raise Fault(405, "仅支持 POST 停止本地模型网关")
        return stop_gateway(server, data)
    if path == "/api/gateway/config":
        if method == "GET":
            return _config_for_http(get_config(server))
        if method == "PUT":
            return _config_for_http(put_config(server, data))
        raise Fault(405, "网关配置接口仅支持 GET / PUT")
    if path in {"/api/gateway/discover", "/api/gateway/translate", "/api/gateway/manifest"}:
        if path == "/api/gateway/discover" and isinstance(data, dict) and data.get("source") == "github":
            raise Fault(400, "请从扩展页面查询 GitHub 仓库")
        return extensions.handle(server, actor, method, path.replace("/api/gateway/", "/api/extensions/"), data)
    if path == "/api/gateway/keys" or path.startswith("/api/gateway/keys/"):
        return handle_keys(server, method, path, data)
    if path == "/api/gateway/test":
        if method != "POST":
            raise Fault(405, "仅支持 POST 执行网关连通性测试")
        return post_test(server, data)
    if path == "/api/gateway/privacy/models" or path.startswith("/api/gateway/privacy/models/"):
        return handle_privacy_models(server, method, path, data)
    if path == "/api/gateway/unrest":
        if method != "POST":
            raise Fault(405, "仅支持 POST 解除冷却")
        return post_unrest(server, data)
    if path == "/api/gateway/reload":
        if method != "POST":
            raise Fault(405, "仅支持 POST 执行热重载")
        return post_reload(server, data)
    raise Fault(404, "找不到该模型网关接口路径")
