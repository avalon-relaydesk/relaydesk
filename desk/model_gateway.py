"""Serve model aliases via the Avalon local BYOK model gateway with routing, usage ledger, and plugins."""
import argparse
from collections import OrderedDict, deque
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from functools import partial
import gzip
import hashlib
import hmac
import http.client
import socketserver
import ssl
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import socket
import threading
import time
from urllib import error, parse, request
import zlib

from . import model_quality, route_groups
from .gateway_keys import GatewayKeyStore
from .model_gateway_protocol import (
    COMPAT_MODES,
    StreamUsageTracker,
    Unsupported,
    extract_usage_from_response,
    response_for,
    sse,
    strip_foreign_thinking_signatures,
    translate_request,
)
from .model_plugins import (
    GatewayPlugin,
    ModelRewritePlugin,
    PluginContext,
    PluginError,
    PrivacyGuardPlugin,
    UsageMetricsPlugin,
    carry_over_plugin_budgets,
    close_plugins,
    load_plugins,
)
from .model_router import (
    DEFAULT_RETRY_STATUSES,
    STAYS_MODES,
    STRATEGIES,
    ModelRouter,
    RoutePausedError,
    RoutePool,
    UpstreamTarget,
    parse_iso_timestamp,
    validate_routing_rule,
)
from .model_usage import (
    UsageLedger,
    UsageRecord,
    estimate_cost_usd,
    extract_agent_name,
    extract_correlation_headers,
)
from .public_text import PRIVATE_MATERIAL

try:
    from .net_bind import ExclusiveTCPServerMixin, service_port_lock
except ImportError:
    class ExclusiveTCPServerMixin:  # type: ignore[no-redef]
        allow_reuse_address = os.name != "nt"

        def server_bind(self):
            if os.name == "nt":
                self.allow_reuse_address = False
                if hasattr(self, "allow_reuse_port"):
                    self.allow_reuse_port = False
                exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                if exclusive is not None and getattr(self, "socket", None) is not None:
                    try:
                        self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
                    except OSError:
                        pass
            else:
                self.allow_reuse_address = True
            super().server_bind()

    def service_port_lock(*_args, **_kwargs):
        return nullcontext(None)

try:
    from .runtime import OwnerBusy
except ImportError:
    class OwnerBusy(RuntimeError):  # type: ignore[no-redef]
        pass

LIMIT = 16 * 1024 * 1024
MAX_STREAM_BYTES = 32 * 1024 * 1024
MAX_STREAM_SECONDS = 300.0
MAX_REQUEST_BYTES = LIMIT
FAILOVER_DEADLINE_SECONDS = 180.0
ROUTES = {"chat": "/chat/completions", "messages": "/messages", "responses": "/responses", "count": "/messages/count_tokens"}
PATHS = {"/v1" + path: protocol for protocol, path in ROUTES.items()}
GEMINI_PATH_RE = re.compile(r"^/v1beta/models/(.+):(generateContent|streamGenerateContent)$")
MODELS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}")
ENV = re.compile(r"[A-Z][A-Z0-9_]{0,127}")
FORBIDDEN_MODEL_SUBSTRINGS = ("..", "//", "\\", "%", "?", "#")
SUPPORTED_PROTOCOLS = ("chat", "messages", "responses", "gemini")
SUPPORTS_HOST_FLAG = True
ALLOWED_TOP_KEYS = frozenset({
    "models", "route_groups", "enabled_models_env", "plugins", "plugin_dir",
    "usage_db", "routing_rules", "auto_pools", "auto_pool_strategy",
    "host", "port", "allow_private_network", "allowed_origins",
    "protocol_compat_mode", "strip_unrepresentable_controls",
    "keys_path", "secrets_env",
})
UPSTREAM_FIELDS = {
    "name", "model", "model_env", "base_url", "base_url_env", "api_key_env", "protocols", "translation_max_tokens",
    "weight", "context_window", "input_cost_per_mtok", "output_cost_per_mtok", "cached_cost_per_mtok",
    "draining", "quota_limit", "quota_reset_at", "provider", "allow_loopback",
}
POOL_FIELDS = {"upstreams", "cooldown_seconds", "retry_statuses", "strategy", "stays", "rules", "paused", "quality_guard"}
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_IPV6_ULA_NET = ipaddress.ip_network("fc00::/7")
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_CORS_ALLOW_METHODS = "GET, POST, OPTIONS"
_CORS_ALLOW_HEADERS = (
    "Authorization, Content-Type, Content-Encoding, x-api-key, x-goog-api-key, "
    "anthropic-version, anthropic-beta, OpenAI-Beta, X-Avalon-Agent, X-Avalon-Session, "
    "X-Avalon-Turn, X-Avalon-Roundtable, X-Avalon-Handoff, X-Avalon-Compacting"
)
_CORS_EXPOSE_HEADERS = "X-Avalon-Stripped-Fields"
_MAX_CHUNK_TRAILERS = 64
_MAX_GROUP_CURSORS = 2048


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class SSRFBlockedError(RequestError):
    """Raised when an upstream host resolves to a blocked non-public IP address."""

    def __init__(self, message):
        super().__init__(403, message)


def validate_model_id(model):
    """Validate model alias / upstream model ID and forbid path-traversal/URI chars."""
    if not isinstance(model, str) or not MODELS.fullmatch(model):
        raise ValueError("invalid model ID")
    if any(bad in model for bad in FORBIDDEN_MODEL_SUBSTRINGS):
        raise ValueError("model ID contains forbidden path traversal or URI characters")
    return model


def is_public_ip(ip_obj):
    """Return True iff ``ip_obj`` is a globally routable public unicast IP address."""
    if isinstance(ip_obj, str):
        ip_obj = ipaddress.ip_address(ip_obj)
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj in _IPV6_ULA_NET:
        return False
    return bool(ip_obj.is_global)


def resolve_and_validate_host(host, port, *, allow_private=False):
    """Resolve ``host`` via DNS and reject any non-public IP unless ``allow_private=True``.

    Returns an ordered list of ``(address_family, ip_str)`` tuples to dial directly,
    preventing TOCTOU DNS Rebinding between validation and TCP connect.
    """
    if not host:
        raise SSRFBlockedError("missing upstream hostname")
    clean_host = host.strip("[]")
    try:
        infos = socket.getaddrinfo(clean_host, int(port), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise RequestError(502, f"DNS resolution failed for upstream host: {exc}") from None
    if not infos:
        raise RequestError(502, "DNS resolution returned no addresses for upstream host")

    targets = []
    seen = set()
    for family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_str = sockaddr[0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            raise SSRFBlockedError("upstream resolved to an invalid IP address") from None
        if not allow_private and not is_public_ip(ip_obj):
            raise SSRFBlockedError(f"upstream host {clean_host} resolved to blocked non-public IP")
        key = (family, ip_str)
        if key not in seen:
            seen.add(key)
            targets.append(key)
    return targets


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that validates DNS against SSRF and dials the pinned IP with original TLS SNI."""

    def __init__(self, host, port=None, *, allow_private=False, context=None, **kwargs):
        if context is None:
            context = ssl.create_default_context()
            context.check_hostname = True
            context.verify_mode = ssl.CERT_REQUIRED
        super().__init__(host, port=port, context=context, **kwargs)
        self._allow_private = bool(allow_private)
        self._pinned_ip = None

    def connect(self):
        orig_host = self.host
        port = self.port or 443
        targets = resolve_and_validate_host(orig_host, port, allow_private=self._allow_private)
        last_err = None
        raw_sock = None
        for _family, ip_str in targets:
            try:
                raw_sock = socket.create_connection(
                    (ip_str, port),
                    timeout=self.timeout,
                    source_address=self.source_address,
                )
                self._pinned_ip = ip_str
                break
            except OSError as exc:
                last_err = exc
        if raw_sock is None:
            raise last_err if last_err is not None else OSError("could not connect to resolved upstream IP")
        try:
            if self._tunnel_host:
                self.sock = raw_sock
                self._tunnel()
                server_hostname = self._tunnel_host
            else:
                server_hostname = orig_host
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)
        except BaseException:
            raw_sock.close()
            raise


class PinnedHTTPSHandler(request.HTTPSHandler):
    """urllib HTTPSHandler enforcing DNS-pinned SSRF protection and strict TLS SNI."""

    def __init__(self, *, allow_private=False, context=None, debuglevel=0):
        if context is None:
            context = ssl.create_default_context()
            context.check_hostname = True
            context.verify_mode = ssl.CERT_REQUIRED
        super().__init__(debuglevel=debuglevel, context=context)
        self._allow_private = bool(allow_private)

    def https_open(self, req):
        allow_private = self._allow_private
        context = self._context

        def _factory(host, **kwargs):
            kwargs.pop("context", None)
            return PinnedHTTPSConnection(host, allow_private=allow_private, context=context, **kwargs)

        return self.do_open(_factory, req)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RequestError(502, "provider redirects are not followed")


def local(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_private_or_loopback_host(host):
    """Return True for localhost, loopback, RFC1918/ULA private, link-local, CGNAT/Tailscale, or 0.0.0.0/::."""
    if not isinstance(host, str) or not host.strip():
        return False
    cleaned = host.strip()
    if local(cleaned):
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified:
        return True
    if ip.version == 4 and ip in _CGNAT_NETWORK:
        return True
    return False


def validate_listen_host(host, *, allow_private_network=False):
    if not isinstance(host, str) or not host.strip() or any(ord(c) <= 32 for c in host.strip()):
        raise ValueError("host must be a valid IP address or localhost")
    cleaned = host.strip()
    if local(cleaned):
        return cleaned
    if allow_private_network and is_private_or_loopback_host(cleaned):
        return cleaned
    raise ValueError("non-loopback bind host requires allow_private_network=true and a private or unspecified IP")


def normalize_origin(origin):
    if not isinstance(origin, str):
        raise ValueError("allowed_origins entries must be strings")
    cleaned = origin.strip()
    if not cleaned or cleaned == "*" or any(ord(c) <= 32 for c in cleaned):
        raise ValueError("allowed_origins entries must be explicit http(s) origins (wildcards are forbidden)")
    parsed = parse.urlsplit(cleaned)
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"invalid CORS origin: {origin}")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


_ENV_DOUBLE_QUOTE_ESCAPES = {
    "\\": "\\",
    '"': '"',
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def unescape_env_double_quoted(inner):
    """Symmetrically unescape a double-quoted .env value written with `\\\\` / `\\\"` escaping."""
    if "\\" not in inner:
        return inner
    out = []
    i = 0
    length = len(inner)
    while i < length:
        ch = inner[i]
        if ch == "\\" and i + 1 < length:
            nxt = inner[i + 1]
            mapped = _ENV_DOUBLE_QUOTE_ESCAPES.get(nxt)
            if mapped is not None:
                out.append(mapped)
            else:
                out.append(ch)
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_secrets_env(path):
    """Read an optional local 0600 KEY=VALUE secrets file (never follows symlinks)."""
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        return {}
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return {}
    result = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] == '"':
            v = unescape_env_double_quoted(v[1:-1])
        elif len(v) >= 2 and v[0] == v[-1] and v[0] == "'":
            v = v[1:-1]
        if k and ENV.fullmatch(k) and v:
            result[k] = v
    return result


def _gunzip_limited(data, max_bytes=MAX_REQUEST_BYTES):
    """Decompress gzip bytes incrementally with strict output cap to prevent zip bombs."""
    out = bytearray()
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
            while True:
                chunk = gz.read(65536)
                if not chunk:
                    break
                if len(out) + len(chunk) > max_bytes:
                    raise RequestError(413, "decompressed request body exceeds limit")
                out.extend(chunk)
    except RequestError:
        raise
    except (OSError, EOFError, zlib.error):
        raise RequestError(400, "invalid gzip request body") from None
    return bytes(out)


def _extract_auth_candidates(headers):
    """Extract non-empty inbound gateway credentials in deterministic priority order."""
    if not headers:
        return []
    lowered = {}
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if v is not None:
                lk = str(k).lower()
                if lk not in lowered or not lowered[lk]:
                    lowered[lk] = str(v)
    candidates = []
    auth_val = lowered.get("authorization", "").strip()
    if len(auth_val) > 7 and auth_val[:7].lower() == "bearer ":
        tok = auth_val[7:].strip()
        if tok:
            candidates.append(tok)
    for key in ("x-api-key", "x-goog-api-key"):
        tok = lowered.get(key, "").strip()
        if tok and tok not in candidates:
            candidates.append(tok)
    return candidates


def _utc_day():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _scrub_secret_text(message, secrets_values=()):
    cleaned = PRIVATE_MATERIAL.sub("[redacted]", str(message))
    for secret in secrets_values:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


def environment(name, environ):
    if not isinstance(name, str) or not ENV.fullmatch(name):
        raise ValueError("invalid environment variable name in routing configuration")
    if not environ.get(name):
        raise ValueError("missing required environment variable: " + name)
    return environ[name]


def read_json(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key")
        return obj
    def invalid(_):
        raise ValueError("non-finite number")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)


class Gateway:
    def __init__(
        self,
        config,
        environ,
        *,
        allowances_state=None,
        allowances_engine=None,
        disable_external_plugins=False,
        disable_admin_routes=False,
        allowed_origins=None,
        allow_private_upstreams=False,
        max_stream_bytes=MAX_STREAM_BYTES,
        max_stream_seconds=MAX_STREAM_SECONDS,
        profile_dir=None,
        keys_path=None,
        secrets_env_path=None,
    ):
        if (not isinstance(config, dict) or config.keys() - ALLOWED_TOP_KEYS
                or not isinstance(config.get("models"), dict) or not config["models"]):
            raise ValueError("configure at least one explicit model route")
        self.disable_external_plugins = bool(disable_external_plugins) or environ.get("AVALON_DISABLE_EXTERNAL_PLUGINS") == "1"
        self.disable_admin_routes = bool(disable_admin_routes)
        self.allow_private_upstreams = bool(allow_private_upstreams)
        self.max_stream_bytes = max(1024, int(max_stream_bytes))
        self.max_stream_seconds = max(0.05, float(max_stream_seconds))
        self.route_groups = route_groups.validate(config.get("route_groups", {}), config["models"])
        route_groups.validate_plugin_targets(self.route_groups, config.get("plugins") or [])
        self._group_lock = threading.Lock()
        self._group_turns = OrderedDict()
        self._group_decisions = deque(maxlen=route_groups.DECISION_LIMIT)

        self.profile_dir = Path(profile_dir) if profile_dir is not None else None

        # Merge optional 0600 secrets.env on top of environ so /v1/gateway/reload picks up rotated secrets.
        resolved_secrets_path = None
        if secrets_env_path is not None:
            resolved_secrets_path = Path(secrets_env_path)
        elif config.get("secrets_env") is not None:
            raw_sec = config["secrets_env"]
            if not isinstance(raw_sec, str) or not raw_sec.strip():
                raise ValueError("secrets_env must be a non-empty file path string")
            p_sec = Path(raw_sec)
            resolved_secrets_path = (self.profile_dir / p_sec) if (self.profile_dir and not p_sec.is_absolute()) else p_sec
        elif self.profile_dir is not None:
            resolved_secrets_path = self.profile_dir / "secrets.env"
        self.secrets_env_path = resolved_secrets_path
        file_secrets = parse_secrets_env(resolved_secrets_path) if resolved_secrets_path is not None else {}
        effective_env = dict(environ)
        effective_env.update(file_secrets)
        self._secret_values = tuple(
            v for v in file_secrets.values() if isinstance(v, str) and len(v) >= 6
        )

        master_key = environment("RELAYDESK_MODEL_KEY", effective_env)
        if len(master_key) < 24:
            raise ValueError("RELAYDESK_MODEL_KEY must be at least 24 characters")
        self.digest = hashlib.sha256(master_key.encode()).digest()
        self.probe_epoch = os.urandom(16).hex()

        allow_private_network = config.get("allow_private_network", False)
        if not isinstance(allow_private_network, bool):
            raise ValueError("allow_private_network must be a boolean")
        self.allow_private_network = allow_private_network

        raw_host = config.get("host", "127.0.0.1")
        self.host = validate_listen_host(raw_host, allow_private_network=self.allow_private_network)

        raw_port = config.get("port", 8771)
        if type(raw_port) is not int or not 1 <= raw_port <= 65535:
            raise ValueError("port must be an integer between 1 and 65535")
        self.port = raw_port

        raw_origins = config.get("allowed_origins", []) if allowed_origins is None else allowed_origins
        if not isinstance(raw_origins, list):
            raise ValueError("allowed_origins must be a list of origin strings")
        normalized_origins = []
        seen_origins = set()
        for item in raw_origins:
            norm = normalize_origin(item)
            if norm not in seen_origins:
                seen_origins.add(norm)
                normalized_origins.append(norm)
        self.allowed_origins = frozenset(normalized_origins)
        self._allowed_origin_set = self.allowed_origins

        compat_mode = config.get("protocol_compat_mode", "lenient")
        if compat_mode not in COMPAT_MODES:
            raise ValueError("protocol_compat_mode must be 'lenient' or 'strict'")
        self.protocol_compat_mode = compat_mode

        strip_unrep = config.get("strip_unrepresentable_controls", False)
        if not isinstance(strip_unrep, bool):
            raise ValueError("strip_unrepresentable_controls must be a boolean")
        self.strip_unrepresentable_controls = strip_unrep

        resolved_keys_path = None
        if keys_path is not None:
            resolved_keys_path = Path(keys_path)
        elif config.get("keys_path") is not None:
            raw_kp = config["keys_path"]
            if not isinstance(raw_kp, str) or not raw_kp.strip():
                raise ValueError("keys_path must be a non-empty file path string")
            p_kp = Path(raw_kp)
            resolved_keys_path = (self.profile_dir / p_kp) if (self.profile_dir and not p_kp.is_absolute()) else p_kp
        elif self.profile_dir is not None:
            resolved_keys_path = self.profile_dir / "keys.json"
        self.keys_path = resolved_keys_path
        self.key_store = GatewayKeyStore(resolved_keys_path) if resolved_keys_path is not None else None

        self._key_budget_lock = threading.Lock()
        self._key_rpm_windows = {}
        self._key_budget_day = _utc_day()
        self._key_daily_tokens = {}
        self._stripped_lock = threading.Lock()
        self._stripped_counts = {}

        enabled = set(config["models"])
        if "enabled_models_env" in config:
            enabled = {s.strip() for s in environment(config["enabled_models_env"], effective_env).split(",")}
            if not enabled or not enabled <= config["models"].keys():
                raise ValueError("model selection contains an unknown route alias")

        usage_db = config.get("usage_db")
        if usage_db is not None and (not isinstance(usage_db, str) or not usage_db.strip()):
            raise ValueError("usage_db must be a non-empty file path string")
        auto_pools = config.get("auto_pools", True)
        if not isinstance(auto_pools, bool):
            raise ValueError("auto_pools must be a boolean")
        auto_pool_strategy = config.get("auto_pool_strategy", "smart")
        if auto_pool_strategy not in STRATEGIES:
            raise ValueError("unsupported auto_pool_strategy")

        self.routes = {}
        self.pools = {}
        for alias, route in config["models"].items():
            validate_model_id(alias)
            if not isinstance(route, dict):
                raise ValueError("invalid model name or routing fields")
            if "upstreams" in route:
                if route.keys() - POOL_FIELDS:
                    raise ValueError("invalid model name or routing fields")
                raw_list = route.get("upstreams")
                if not isinstance(raw_list, list) or not raw_list:
                    raise ValueError("upstreams must be a non-empty list")
            else:
                if (route.keys() - (UPSTREAM_FIELDS | (POOL_FIELDS - {"upstreams"}))
                        or len(route.keys() & {"model", "model_env"}) != 1):
                    raise ValueError("invalid model name or routing fields")
                raw_list = [{k: v for k, v in route.items() if k in UPSTREAM_FIELDS}]
            if alias not in enabled:
                continue
            targets = tuple(self._parse_upstream(alias, idx, spec, effective_env) for idx, spec in enumerate(raw_list))
            cooldown = route.get("cooldown_seconds", 60)
            if not isinstance(cooldown, (int, float)) or isinstance(cooldown, bool) or cooldown < 0:
                raise ValueError("cooldown_seconds must be a non-negative number")
            retry_codes = route.get("retry_statuses")
            if retry_codes is None:
                retry_set = DEFAULT_RETRY_STATUSES
            else:
                if not isinstance(retry_codes, list) or any(type(c) is not int or not 400 <= c < 600 for c in retry_codes):
                    raise ValueError("retry_statuses must be a list of HTTP error codes")
                retry_set = frozenset(retry_codes)
            strategy = route.get("strategy", "order")
            if strategy not in STRATEGIES:
                raise ValueError(f"unsupported routing strategy: {strategy}")
            stays = route.get("stays", "auto")
            if stays not in STAYS_MODES:
                raise ValueError(f"unsupported stays mode: {stays}")
            raw_rules = route.get("rules") or []
            if not isinstance(raw_rules, list):
                raise ValueError("route rules must be a list")
            parsed_rules = tuple(validate_routing_rule(r) for r in raw_rules)
            paused = route.get("paused", False)
            if not isinstance(paused, bool):
                raise ValueError("paused must be a boolean")

            guard = route.get("quality_guard", "observe")
            if guard not in ("observe", "strict"):
                raise ValueError("quality_guard must be observe or strict")
            self.pools[alias] = RoutePool(
                quality_guard=guard,
                alias=alias,
                upstreams=targets,
                cooldown_seconds=float(cooldown),
                retry_statuses=retry_set,
                strategy=strategy,
                stays=stays,
                rules=parsed_rules,
                paused=paused,
                auto_synthesized=False,
            )

        raw_global_rules = config.get("routing_rules")
        if raw_global_rules is not None and not isinstance(raw_global_rules, list):
            raise ValueError("routing_rules must be a list")
        self.router = ModelRouter(
            self.pools,
            rules=raw_global_rules,
            group_aliases=self.route_groups,
            auto_pools=auto_pools,
            auto_pool_strategy=auto_pool_strategy,
        )
        self.pools = self.router.pools
        for alias, pool in self.pools.items():
            primary = pool.upstreams[0]
            self.routes[alias] = (primary.model, primary.base, primary.key, list(primary.protocols), primary.limit)

        self._strict_quality = any(p.quality_guard == "strict" for p in self.pools.values())
        self._quality_secrets = tuple({t.key for p in self.pools.values() for t in p.upstreams if t.key})
        self.usage_ledger = UsageLedger(usage_db)
        self.allowances_engine = allowances_engine
        if allowances_state is not None:
            self.allowances_state = Path(allowances_state)
        elif usage_db:
            self.allowances_state = Path(usage_db).resolve().parent
        elif effective_env.get("AVALON_STATE_DIR") or effective_env.get("RELAYDESK_STATE_DIR"):
            self.allowances_state = Path(effective_env.get("AVALON_STATE_DIR") or effective_env.get("RELAYDESK_STATE_DIR"))
        else:
            self.allowances_state = None
        resolved_state_dir = self.allowances_state or (
            self.profile_dir.parent if self.profile_dir is not None else None
        )
        self.state_dir = resolved_state_dir
        try:
            self.plugins = load_plugins(
                config.get("plugins"),
                plugin_dir=config.get("plugin_dir"),
                allow_external=not self.disable_external_plugins,
                state_dir=resolved_state_dir,
            )
        except Exception:
            self.usage_ledger.close()
            raise
        if not any(isinstance(p, UsageMetricsPlugin) for p in self.plugins):
            self.metrics_plugin = UsageMetricsPlugin()
        else:
            self.metrics_plugin = next(p for p in self.plugins if isinstance(p, UsageMetricsPlugin))

    def record_upstream_headers(self, target, alias, headers):
        """Passively feed upstream x-ratelimit-* / retry-after headers into AllowancesEngine."""
        if not headers:
            return None
        engine = self.allowances_engine
        if engine is None and self.allowances_state is not None:
            from . import allowances
            engine = allowances.get_engine(self.allowances_state)
        if engine is None:
            return None
        provider = (
            (target.provider if target and getattr(target, "provider", "") else "")
            or (target.name if target else "")
            or (target.model if target else "")
            or alias
        )
        try:
            return engine.record_headers(provider, headers, alias=alias)
        except Exception:
            return None

    def _parse_upstream(self, alias, idx, spec, environ):
        if (not isinstance(spec, dict) or spec.keys() - UPSTREAM_FIELDS
                or len(spec.keys() & {"model", "model_env"}) != 1
                or len(spec.keys() & {"base_url", "base_url_env"}) != 1):
            raise ValueError("invalid model name or routing fields")
        model = environment(spec["model_env"], environ) if "model_env" in spec else spec["model"]
        try:
            validate_model_id(model)
        except ValueError:
            raise ValueError("invalid upstream model ID") from None
        if "base_url" in spec:
            raw_base = spec["base_url"]
            if not isinstance(raw_base, str) or not raw_base.strip():
                raise ValueError("base_url must be a non-empty URL string")
            base = raw_base.strip().rstrip("/")
        else:
            base = environment(spec.get("base_url_env"), environ).rstrip("/")
        url = parse.urlsplit(base)
        allow_http_host = local(url.hostname) or (
            self.allow_private_network and is_private_or_loopback_host(url.hostname)
        )
        if (not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment
                or "\\" in base or any(ord(c) <= 32 for c in base) or
                not (url.scheme == "https" or (url.scheme == "http" and allow_http_host))):
            raise ValueError("use a final HTTPS API prefix, or an explicitly configured local HTTP service")
        allow_loopback = spec.get("allow_loopback", False)
        if not isinstance(allow_loopback, bool):
            raise ValueError("allow_loopback must be a boolean")
        if url.scheme == "https" and not self.allow_private_upstreams:
            try:
                literal_ip = ipaddress.ip_address(url.hostname.strip("[]"))
            except ValueError:
                literal_ip = None
            if literal_ip is not None and not is_public_ip(literal_ip):
                if not (allow_loopback and literal_ip.is_loopback):
                    raise ValueError("remote HTTPS upstream cannot target a private, loopback, CGNAT, or link-local IP")
        key = environment(spec["api_key_env"], environ) if "api_key_env" in spec else None
        if not key and not allow_http_host:
            raise ValueError("remote routes require a provider-issued API key")
        if key and hmac.compare_digest(hashlib.sha256(key.encode()).digest(), self.digest):
            raise ValueError("inbound and provider keys must be separate")
        protocols = spec.get("protocols")
        if not isinstance(protocols, list) or not protocols or any(p not in SUPPORTED_PROTOCOLS for p in protocols):
            raise ValueError("declare supported native protocols for each route")
        limit = spec.get("translation_max_tokens")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 1048576):
            raise ValueError("translation_max_tokens must be a positive integer")
        name = spec.get("name") or f"{alias}#{idx}"
        if not isinstance(name, str) or not name.strip():
            raise ValueError("upstream name must be a non-empty string")

        weight = spec.get("weight", 1.0)
        if not isinstance(weight, (int, float)) or isinstance(weight, bool) or weight <= 0:
            raise ValueError("upstream weight must be a positive number")
        context_window = spec.get("context_window")
        if context_window is not None and (type(context_window) is not int or context_window < 1):
            raise ValueError("context_window must be a positive integer")
        costs = {}
        for ck in ("input_cost_per_mtok", "output_cost_per_mtok", "cached_cost_per_mtok"):
            cv = spec.get(ck)
            if cv is not None and (not isinstance(cv, (int, float)) or isinstance(cv, bool) or cv < 0):
                raise ValueError(f"{ck} must be a non-negative number")
            costs[ck] = float(cv) if cv is not None else None
        draining = spec.get("draining", False)
        if not isinstance(draining, bool):
            raise ValueError("draining must be a boolean")
        quota_limit = spec.get("quota_limit")
        if quota_limit is not None and (type(quota_limit) is not int or quota_limit < 1):
            raise ValueError("quota_limit must be a positive integer")
        quota_reset_at = parse_iso_timestamp(spec.get("quota_reset_at"))
        provider = spec.get("provider", "")
        if not isinstance(provider, str):
            raise ValueError("provider must be a string")

        return UpstreamTarget(
            name=name.strip(),
            model=model,
            base=base,
            key=key,
            protocols=tuple(protocols),
            limit=limit,
            weight=float(weight),
            context_window=context_window,
            input_cost_per_mtok=costs["input_cost_per_mtok"],
            output_cost_per_mtok=costs["output_cost_per_mtok"],
            cached_cost_per_mtok=costs["cached_cost_per_mtok"],
            draining=draining,
            quota_limit=quota_limit,
            quota_reset_at=quota_reset_at,
            provider=provider.strip().lower(),
        )

    def authenticate(self, headers, *, alias=None):
        """Authenticate inbound headers against master key or managed GatewayKeyStore.

        Allows clients that send multiple auth headers (e.g. Authorization + placeholder
        x-api-key) by accepting the first header that matches a valid gateway key.
        """
        candidates = _extract_auth_candidates(headers)
        for token in candidates:
            if hmac.compare_digest(hashlib.sha256(token.encode("utf-8")).digest(), self.digest):
                return {
                    "is_master": True,
                    "key_id": "master",
                    "label": "master",
                    "agent_id": None,
                    "allowed_aliases": None,
                    "rpm_limit": None,
                    "daily_token_limit": None,
                }
            if self.key_store is not None:
                matched = self.key_store.verify_key(token, alias=alias)
                if matched is not None:
                    return {**matched, "is_master": False}
        return None

    def authenticated(self, headers):
        return self.authenticate(headers) is not None

    @staticmethod
    def is_alias_allowed(auth_info, alias):
        if not auth_info or auth_info.get("is_master"):
            return True
        return GatewayKeyStore.alias_allowed(auth_info, alias)

    def _group_redirected(self, alias):
        # Check the built-in plugin's first match without invoking hooks during discovery.
        for plugin in self.plugins:
            if isinstance(plugin, ModelRewritePlugin):
                target = next((dest for pattern, dest in plugin.rules if fnmatchcase(alias, pattern)), alias)
                if target != alias:
                    return True
        return False

    def _group_members(self, name, auth_info, decision=None):
        group = self.route_groups[name]
        granted = self.is_alias_allowed(auth_info, name)
        members = []
        for member in group["members"]:
            if granted and self.is_alias_allowed(auth_info, member):
                members.append(member)
            elif decision:
                decision.reasons[member] = "denied"
        if not members:
            if decision:
                decision.stage = "denied"
            raise RequestError(403, "gateway key does not permit this route group and any of its members")
        if group["paused"]:
            if decision:
                decision.stage = "paused"
            raise RequestError(503, "route group is paused")
        if self._group_redirected(name):
            if decision:
                decision.stage = "redirect"
            raise RequestError(403, "route group redirects are not allowed")
        active = []
        for member in members:
            if member not in self.pools:
                reason = "disabled"
            elif self.pools[member].paused:
                reason = "paused"
            elif self._group_redirected(member):
                reason = "rewrite"
            else:
                active.append(member)
                continue
            if decision:
                decision.reasons[member] = reason
        if not active:
            if decision:
                decision.stage = "no_member"
            raise RequestError(503, "no active route group members")
        return active

    def _group_listable(self, alias, headers, agent):
        try:
            resolved, _ = self.router.evaluate_rules(alias, None, headers, agent=agent, group_request=True)
        except RoutePausedError:
            return False
        return resolved == alias

    def visible_aliases(self, auth_info, headers=None):
        aliases = [a for a in self.routes if self.is_alias_allowed(auth_info, a)]
        agent = (auth_info or {}).get("agent_id")
        for name in self.route_groups:
            try:
                members = self._group_members(name, auth_info)
            except RequestError:
                continue
            if self._group_listable(name, headers, agent) and any(self._group_listable(m, headers, agent) for m in members):
                aliases.append(name)
        return aliases

    def _group_member(self, name, auth_info, protocol, payload, headers, query, decision=None):
        """Choose one existing pool. Only that pool can acquire, retry or charge a request."""
        members = self._group_members(name, auth_info, decision)
        agent = (auth_info or {}).get("agent_id")
        try:
            resolved, _ = self.router.evaluate_rules(name, payload, headers, agent=agent, group_request=True)
        except RoutePausedError:
            if decision:
                decision.stage = "rule_pause"
            raise RequestError(503, "route group paused by routing rule") from None
        if resolved != name:
            if decision:
                decision.stage = "redirect"
            raise RequestError(403, "route group redirects are not allowed")

        native = "messages" if protocol == "count" else protocol
        native_only = (protocol == "count" or (protocol == "messages" and query == "beta=true")
                       or (self.protocol_compat_mode == "strict" and (
                           model_quality.header(headers, "anthropic-beta") or model_quality.header(headers, "openai-beta"))))
        direct, compatible = [], []
        for member in members:
            try:
                resolved, prefer = self.router.evaluate_rules(
                    member, payload | {"model": member}, headers, agent=agent, group_request=True
                )
            except RoutePausedError:
                if decision:
                    decision.reasons[member] = "rule_pause"
                continue
            if resolved != member:
                if decision:
                    decision.reasons[member] = "rule_redirect"
                continue
            targets = self.pools[member].upstreams
            choices = direct if any(native in t.protocols for t in targets) else compatible
            choices.append((member, prefer))
        choices = direct or compatible
        if decision:
            if direct or native_only:
                for member, _ in compatible:
                    decision.reasons[member] = "native_required" if native_only else "native_first"
            if direct or not native_only:
                for member, _ in choices:
                    decision.reasons[member] = "eligible"
        if not choices:
            if decision:
                decision.stage = "no_member"
            raise RequestError(503, "no route group members available under current routing rules")
        if not direct and native_only:
            if decision:
                decision.stage = "native_required"
            raise RequestError(422, "requested protocol requires a native route group member")
        if decision:
            decision.stage = "budget"
        self.check_key_budget(auth_info)
        index = 0
        if self.route_groups[name]["strategy"] == "rotate" and len(choices) > 1:
            # Isolate restricted keys and conditional subsets. The bounded cursor cache
            # holds only key IDs and aliases, never credentials or request content.
            key_id = (auth_info or {}).get("key_id", "master")
            cursor = (name, key_id, tuple(member for member, _ in choices))
            with self._group_lock:
                index = self._group_turns.pop(cursor, 0)
                self._group_turns[cursor] = (index + 1) % len(choices)
                if len(self._group_turns) > _MAX_GROUP_CURSORS:
                    self._group_turns.popitem(last=False)
        if decision:
            decision.stage = "no_target"
            decision.position = index + 1
            for i, (member, _) in enumerate(choices):
                decision.reasons[member] = "selected" if i == index else self.route_groups[name]["strategy"]
        return (*choices[index], native if native_only else None)

    def is_origin_allowed(self, origin):
        if not origin:
            return True
        if not self._allowed_origin_set:
            return False
        try:
            norm = normalize_origin(origin)
        except ValueError:
            return False
        return norm in self._allowed_origin_set

    def _record_stripped_fields(self, fields_list):
        if not fields_list:
            return
        with self._stripped_lock:
            for name in fields_list:
                self._stripped_counts[name] = self._stripped_counts.get(name, 0) + 1

    def check_key_budget(self, auth_info):
        """Enforce per-key RPM and daily token limits for scoped managed keys."""
        if not auth_info or auth_info.get("is_master"):
            return
        key_id = auth_info.get("key_id")
        rpm_limit = auth_info.get("rpm_limit")
        daily_limit = auth_info.get("daily_token_limit")
        if not key_id or (rpm_limit is None and daily_limit is None):
            return
        now = time.monotonic()
        with self._key_budget_lock:
            today = _utc_day()
            if self._key_budget_day != today:
                self._key_budget_day = today
                self._key_daily_tokens.clear()
            if daily_limit is not None and self._key_daily_tokens.get(key_id, 0) >= daily_limit:
                raise RequestError(429, f"gateway key {key_id} exceeded daily token limit ({daily_limit})")
            if rpm_limit is not None:
                q = self._key_rpm_windows.setdefault(key_id, deque())
                while q and q[0] <= now - 60.0:
                    q.popleft()
                if len(q) >= rpm_limit:
                    raise RequestError(429, f"gateway key {key_id} exceeded rate limit ({rpm_limit} rpm)")
                q.append(now)

    def record_key_tokens(self, key_id, prompt_tokens, completion_tokens):
        if not key_id or key_id == "master":
            return
        total = max(0, int(prompt_tokens or 0)) + max(0, int(completion_tokens or 0))
        if total <= 0:
            return
        with self._key_budget_lock:
            today = _utc_day()
            if self._key_budget_day != today:
                self._key_budget_day = today
                self._key_daily_tokens.clear()
            self._key_daily_tokens[key_id] = self._key_daily_tokens.get(key_id, 0) + total

    def carry_over_key_budgets(self, previous):
        """Preserve in-memory per-key RPM windows and daily token counts across hot reload."""
        if previous is None or previous is self:
            return
        now = time.monotonic()
        today = _utc_day()
        with previous._key_budget_lock:
            prev_daily = dict(previous._key_daily_tokens) if previous._key_budget_day == today else {}
            prev_rpm = {
                kid: deque(ts for ts in q if ts > now - 60.0)
                for kid, q in previous._key_rpm_windows.items()
            }
        with self._key_budget_lock:
            if self._key_budget_day != today:
                self._key_budget_day = today
                self._key_daily_tokens.clear()
            for kid, count in prev_daily.items():
                self._key_daily_tokens[kid] = self._key_daily_tokens.get(kid, 0) + count
            for kid, q in prev_rpm.items():
                if q:
                    target_q = self._key_rpm_windows.setdefault(kid, deque())
                    target_q.extendleft(reversed(q))

    def _ordered_upstreams(self, alias, payload=None, headers=None, *, prefer_upstream=None, native_required=None):
        return self.router.select_upstreams(
            alias, payload, headers, prefer_upstream=prefer_upstream, native_required=native_required
        )

    def mark_cooldown(self, alias, idx, *, retry_after_seconds=None, headers=None):
        return self.router.mark_cooldown(alias, idx, retry_after_seconds=retry_after_seconds, headers=headers)

    def clear_cooldown(self, alias, idx):
        return self.router.clear_cooldown(alias, idx)

    def unrest(self, alias, upstream_index=None):
        return self.router.unrest(alias, upstream_index)

    def unrest_all(self):
        return self.router.unrest_all()

    def record_failover(self):
        self.router.record_failover()

    def _masking_status(self):
        for plugin in self.plugins:
            if isinstance(plugin, PrivacyGuardPlugin):
                st = plugin.status()
                return {"mode": st["mode"], "hits": st["hits"]}
        return {"mode": "off", "hits": 0}

    def status_snapshot(self):
        routes_info, failovers = self.router.status_snapshot()
        with self._group_lock:
            decisions = list(self._group_decisions)
        plugin_statuses = [p.status() for p in self.plugins]
        if self.metrics_plugin not in self.plugins:
            plugin_statuses.append(self.metrics_plugin.status())
        with self._stripped_lock:
            stripped_counts = dict(self._stripped_counts)
        return {
            "service": "avalon-model-gateway",
            "host": self.host,
            "allow_private_network": self.allow_private_network,
            "allowed_origins": sorted(self.allowed_origins),
            "protocol_compat_mode": self.protocol_compat_mode,
            "stripped_fields": stripped_counts,
            "routes": routes_info,
            "route_groups": self.route_groups,
            "group_decisions": route_groups.public_decisions(decisions, self.route_groups),
            "failovers": failovers,
            "plugins": plugin_statuses,
            "masking": self._masking_status(),
            "usage_summary": self.usage_ledger.summary(),
        }

    def close(self):
        if getattr(self, "_closed", False):
            return
        self._closed = True
        close_plugins(getattr(self, "plugins", ()) or ())
        ledger = getattr(self, "usage_ledger", None)
        if ledger is not None:
            try:
                ledger.close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def usage_report(self, limit=50, *, alias=None, model=None, agent=None, include_probes=True):
        return self.usage_ledger.report(limit=limit, alias=alias, model=model, agent=agent, include_probes=include_probes)

    def _select_native_protocol(self, protocol, target):
        native = protocol if protocol != "count" else "messages"
        if native in target.protocols:
            return native
        if protocol == "count":
            raise RequestError(422, "requested protocol requires native support on this model route")
        for candidate in ("chat", "messages", "responses", "gemini"):
            if candidate in target.protocols:
                return candidate
        raise RequestError(422, "requested protocol requires native support on this model route")

    def prepare_for_target(self, protocol, body, headers, target, query="", ctx=None, quality=None):
        native = self._select_native_protocol(protocol, target)
        translated = native != protocol and protocol != "count"
        if quality:
            quality.prepare(target, native)
        if query:
            if protocol == "gemini":
                if query != "alt=sse":
                    raise RequestError(422, "unsupported query for this protocol")
            elif query != "beta=true" or protocol not in ("messages", "count") or translated:
                raise RequestError(422, "unsupported query for this protocol")
        if "stream" in body and not isinstance(body["stream"], bool):
            raise RequestError(400, "stream must be a boolean")

        upstream = body | {"model": target.model}
        stripped_fields = []
        if translated:
            if model_quality.header(headers, "anthropic-beta"):
                if self.protocol_compat_mode == "lenient":
                    stripped_fields.append("anthropic-beta")
                else:
                    raise RequestError(422, "Anthropic beta features require a native Messages route")
            if model_quality.header(headers, "openai-beta"):
                if self.protocol_compat_mode == "strict":
                    raise RequestError(422, "OpenAI beta features require a native route")
                stripped_fields.append("openai-beta")
            try:
                upstream = translate_request(
                    protocol,
                    native,
                    upstream,
                    default_max_tokens=target.limit,
                    compat_mode=self.protocol_compat_mode,
                    strip_unrepresentable_controls=self.strip_unrepresentable_controls,
                    stripped_fields=stripped_fields,
                )
            except (KeyError, TypeError, ValueError, RecursionError) as exc:
                reason = str(exc) if isinstance(exc, Unsupported) else "invalid protocol fields"
                if quality:
                    quality.unsupported(reason)
                raise RequestError(422, reason) from None
            if stripped_fields:
                self._record_stripped_fields(stripped_fields)
                if ctx is not None:
                    ctx.metadata["stripped_fields"] = list(stripped_fields)

        stream_upstream = bool(body.get("stream")) and not translated
        if native == "gemini":
            upstream = {k: v for k, v in upstream.items() if k not in {"model", "stream"}}
            action = "streamGenerateContent?alt=sse" if stream_upstream else "generateContent"
            suffix = f"/models/{target.model}:{action}"
        else:
            suffix = ROUTES["count" if protocol == "count" else native] + ("?" + query if query else "")

        outgoing = {
            "Content-Type": "application/json",
            "Via": "1.1 RelayDesk",
            "Accept": "text/event-stream" if stream_upstream else "application/json",
        }
        if agent := model_quality.header(headers, "user-agent"):
            outgoing["User-Agent"] = agent
        if target.key:
            if native == "messages":
                outgoing["x-api-key"] = target.key
            elif native == "gemini":
                outgoing["x-goog-api-key"] = target.key
            else:
                outgoing["Authorization"] = "Bearer " + target.key
        if native == "messages":
            outgoing["anthropic-version"] = model_quality.header(headers, "anthropic-version") or "2023-06-01"
            if not translated and (beta := model_quality.header(headers, "anthropic-beta")):
                outgoing["anthropic-beta"] = beta
        elif native in ("chat", "responses") and not translated and (beta := model_quality.header(headers, "openai-beta")):
            outgoing["OpenAI-Beta"] = beta

        if ctx is not None:
            ctx.metadata["target_input_cost_per_mtok"] = target.input_cost_per_mtok
            ctx.metadata["target_output_cost_per_mtok"] = target.output_cost_per_mtok
            ctx.metadata["target_cached_cost_per_mtok"] = target.cached_cost_per_mtok
            ctx.metadata["native_protocol"] = native
            privacy_applied = bool(ctx.metadata.get("_gateway_privacy_applied"))
            for plugin in self.plugins:
                if privacy_applied and isinstance(plugin, PrivacyGuardPlugin):
                    continue
                try:
                    outgoing, upstream = plugin.before_upstream(ctx, outgoing, upstream)
                except PluginError as exc:
                    raise RequestError(exc.status, str(exc)) from None

        if quality:
            # urllib collapses case variants as it builds Request. Compare the actual last value.
            quality.outgoing(upstream, {k.lower(): v for k, v in outgoing.items()}, stripped_fields)
            if quality.strict and quality.data["loss"]:
                quality.data["blocked"] = True
                raise RequestError(422, "quality guard: cannot preserve " + ", ".join(quality.data["loss"]))
        return request.Request(
            target.base + suffix,
            data=json.dumps(upstream, ensure_ascii=False, allow_nan=False).encode(),
            headers=outgoing,
        ), translated

    def prepare(self, protocol, body, headers, query=""):
        if not isinstance(body, dict) or not isinstance(body.get("model"), str):
            raise RequestError(400, "a model alias is required")
        alias = body["model"]
        grouped = alias in self.route_groups
        prefer = native = quality = None
        if grouped:
            alias, prefer, native = self._group_member(alias, None, protocol, body, headers, query)
            body = body | {"model": alias}
        if alias not in self.pools:
            raise RequestError(404, "model alias not configured")
        pool = self.pools[alias]
        if pool.quality_guard == "strict":
            quality = model_quality.Observation(body, headers, protocol, self._quality_secrets, query=query)
            quality.protect(True)
            quality.after_mask(body, headers, "off")
            if quality.native_required():
                native = "messages" if protocol == "count" else protocol
        if grouped or native:
            candidates = self._ordered_upstreams(alias, body, headers, prefer_upstream=prefer, native_required=native)
            if not candidates:
                raise RequestError(422, "no compatible upstream for the selected route")
            target = candidates[0][1]
        else:
            target = pool.upstreams[0]
        return self.prepare_for_target(protocol, body, headers, target, query=query, quality=quality)


class _ReloadBusy(RequestError):
    def __init__(self):
        super().__init__(409, "gateway has active requests or another reload in progress; retry reload when idle")


class _GatewayReloader:
    """Swap gateways only between requests. No lock is held while serving a stream."""

    def __init__(self, server, build_gateway):
        self.server = server
        self.build_gateway = build_gateway
        self._reload_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active = 0
        self._stopped = False
        server.gateway_request = self.request
        server.reload_config = partial(self.reload, from_request=True)

    @contextmanager
    def request(self):
        with self._state_lock:
            self._active += 1
        try:
            yield
        finally:
            with self._state_lock:
                self._active -= 1

    def stop(self):
        with self._state_lock:
            self._stopped = True

    def _check_idle(self, from_request):
        # Only an authenticated HTTP reload counts itself. SIGHUP never does.
        if self._stopped or self._active != int(from_request):
            raise _ReloadBusy()

    def reload(self, *, from_request=False):
        if not self._reload_lock.acquire(blocking=False):
            raise _ReloadBusy()
        try:
            with self._state_lock:
                self._check_idle(from_request)
            fresh = self.build_gateway()
            try:
                # Requests may have started or completed while loading the new configuration.
                with self._state_lock:
                    self._check_idle(from_request)
                    old = self.server.gateway
                    fresh.carry_over_key_budgets(old)
                    carry_over_plugin_budgets(fresh.plugins, old.plugins, fresh.routes)
                    self.server.gateway = fresh
            except Exception:
                fresh.close()
                raise
            old.close()
        finally:
            self._reload_lock.release()


class GatewayHTTPServer(ExclusiveTCPServerMixin, ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"
    request_queue_size = 128

    def server_close(self):
        try:
            super().server_close()
        finally:
            gw = getattr(self, "gateway", None)
            if gw is not None and hasattr(gw, "close"):
                try:
                    gw.close()
                except Exception:
                    pass


class UnixThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    """POSIX Unix Domain Socket HTTP server (binds zero TCP ports for sandbox sidecars)."""

    daemon_threads = True
    request_queue_size = 128
    address_family = getattr(socket, "AF_UNIX", socket.AF_INET)

    def __init__(self, socket_path, RequestHandlerClass, *, bind_and_activate=True):
        if os.name == "nt" or not hasattr(socket, "AF_UNIX"):
            raise OSError("Unix domain sockets (--unix-socket) are only supported on POSIX platforms")
        self._socket_path = Path(socket_path)
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self._socket_path.exists():
            import stat as _stat
            st = self._socket_path.lstat()
            if _stat.S_ISSOCK(st.st_mode):
                self._socket_path.unlink()
            else:
                raise OSError(f"refusing to overwrite non-socket file: {self._socket_path}")
        super().__init__(str(self._socket_path), RequestHandlerClass, bind_and_activate=bind_and_activate)

    def server_bind(self):
        self.socket.bind(self.server_address)
        self.server_name = "unix"
        self.server_port = 0

    def get_request(self):
        conn, _addr = self.socket.accept()
        return conn, ("unix", 0)

    def server_close(self):
        try:
            super().server_close()
        finally:
            gw = getattr(self, "gateway", None)
            if gw is not None and hasattr(gw, "close"):
                try:
                    gw.close()
                except Exception:
                    pass
            try:
                if getattr(self, "_socket_path", None) and self._socket_path.exists():
                    self._socket_path.unlink()
            except OSError:
                pass


class Handler(BaseHTTPRequestHandler):
    timeout = 30
    server_version = "RelayDesk-Model/3"
    sys_version = ""

    def log_message(self, *args):
        pass

    def _allowed_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return None
        gw = getattr(self.server, "gateway", None)
        if gw is not None and gw.is_origin_allowed(origin):
            return origin.strip()
        return None

    def _admin_routes_disabled(self):
        gw = getattr(self.server, "gateway", None)
        return bool(
            getattr(self.server, "disable_admin_routes", False)
            or (gw is not None and getattr(gw, "disable_admin_routes", False))
        )

    def auth(self):
        gw = self.server.gateway
        origin = self.headers.get("Origin")
        if origin and not gw.is_origin_allowed(origin):
            raise RequestError(401, "model gateway authentication required")
        try:
            auth_info = gw.authenticate(self.headers)
        except (OSError, ValueError, RecursionError):
            raise RequestError(503, "gateway key store unavailable") from None
        if auth_info is None:
            raise RequestError(401, "model gateway authentication required")
        return auth_info

    def headers_for(self, status, media, length=None, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        allowed_origin = self._allowed_origin()
        if allowed_origin:
            self.send_header("Access-Control-Allow-Origin", allowed_origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Expose-Headers", _CORS_EXPOSE_HEADERS)
        if extra_headers:
            for key, value in extra_headers.items():
                if not key or value is None:
                    continue
                k_clean = str(key).replace("\r", "").replace("\n", "").strip()
                v_clean = str(value).replace("\r", "").replace("\n", "").strip()
                if k_clean and v_clean:
                    self.send_header(k_clean, v_clean)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def body(self, status, data, extra_headers=None):
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.headers_for(status, "application/json", len(encoded), extra_headers=extra_headers)
        self.wfile.write(encoded)

    def fail(self, exc):
        typ = {
            400: "invalid_request_error", 401: "authentication_error", 402: "budget_exceeded_error",
            403: "permission_error",
            404: "not_found_error", 413: "invalid_request_error", 415: "invalid_request_error",
            422: "invalid_request_error", 429: "rate_limit_error", 503: "overloaded_error",
        }.get(exc.status, "api_error")
        self.body(exc.status, {"type": "error", "error": {"type": typ, "message": str(exc)}})

    def do_OPTIONS(self):
        allowed_origin = self._allowed_origin()
        if not allowed_origin:
            self.fail(RequestError(403, "CORS origin not allowed"))
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", allowed_origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", _CORS_ALLOW_METHODS)
        self.send_header("Access-Control-Allow-Headers", _CORS_ALLOW_HEADERS)
        self.send_header("Access-Control-Expose-Headers", _CORS_EXPOSE_HEADERS)
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _run_stream_plugins(self, gw, ctx, chunk):
        out = chunk
        for plugin in gw.plugins:
            out = plugin.on_stream_event(ctx, out)
        return out

    def _relay_native_stream(self, gw, ctx, response, extra_headers, tracker):
        """Return status and whether the HTTP response was committed to the caller."""
        sent = False
        total = 0
        opened = time.monotonic()
        try:
            while True:
                try:
                    chunk = response.read1(65536)
                except (HTTPException, OSError):
                    return 502, sent, "upstream stream interrupted"
                total += len(chunk)
                if total > gw.max_stream_bytes:
                    return 502, sent, "upstream stream exceeded byte limit"
                if time.monotonic() - opened > gw.max_stream_seconds:
                    return 504, sent, "upstream stream exceeded duration limit"
                tracker.feed(chunk)
                if tracker.abort_reason:
                    return 502, sent, "upstream stream interrupted"
                emitted = self._run_stream_plugins(gw, ctx, chunk)
                if emitted or not chunk:
                    if not sent:
                        sent = True
                        self.headers_for(200, "text/event-stream", extra_headers=extra_headers)
                    if emitted:
                        self.wfile.write(emitted)
                        self.wfile.flush()
                if not chunk:
                    return 200, sent, ""
        except PluginError as exc:
            detail = "SSE line limit exceeded" if str(exc).startswith("SSE line limit exceeded") else "stream plugin rejected the event"
            return exc.status, sent, detail
        except (HTTPException, OSError):
            return 499, sent, "client disconnected during stream"
        except (ValueError, TypeError, KeyError, RecursionError):
            return 502, sent, "invalid event stream"

    def _notify_success(self, gw, ctx, result):
        out = result
        for plugin in gw.plugins:
            out = plugin.after_response(ctx, out)
        if gw.metrics_plugin not in gw.plugins:
            gw.metrics_plugin.after_response(ctx, out)
        return out

    def _notify_usage(self, gw, ctx, record):
        ctx.usage = dict(record)
        for plugin in gw.plugins:
            plugin.on_usage(ctx, record)
        if gw.metrics_plugin not in gw.plugins:
            gw.metrics_plugin.on_usage(ctx, record)

    def _notify_error(self, gw, ctx, status, reason):
        for plugin in gw.plugins:
            plugin.on_error(ctx, status, reason)
        if gw.metrics_plugin not in gw.plugins:
            gw.metrics_plugin.on_error(ctx, status, reason)

    def _record_usage(
        self,
        gw,
        ctx,
        target,
        *,
        status,
        prompt_tokens=0,
        completion_tokens=0,
        cached_tokens=0,
        ttft_ms=0.0,
        tps=0.0,
        latency_ms=0.0,
        failover_hops=0,
        decision=None,
    ):
        cost = estimate_cost_usd(
            prompt_tokens,
            completion_tokens,
            cached_tokens,
            input_cost_per_mtok=target.input_cost_per_mtok if target else None,
            output_cost_per_mtok=target.output_cost_per_mtok if target else None,
            cached_cost_per_mtok=target.cached_cost_per_mtok if target else None,
        )
        requested = (self.quality.data["requested"] or "[redacted]") if getattr(self, "quality", None) else ctx.requested_model
        entry = UsageRecord(
            alias=ctx.alias or requested,
            model=target.model if target else requested,
            upstream_name=target.name if target else "",
            protocol=ctx.protocol,
            agent=ctx.agent,
            status=status,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            estimated_cost_usd=cost,
            ttft_ms=ttft_ms,
            tps=tps,
            latency_ms=latency_ms,
            failover_hops=failover_hops,
            roundtable_id=ctx.roundtable_id,
            handoff_id=ctx.handoff_id,
        )
        receipt = self.quality.receipt(status) if getattr(self, "quality", None) else None
        stored = gw.usage_ledger.record(entry, quality=receipt)
        if decision:
            decision.record_usage(stored)
        gw.record_key_tokens(ctx.metadata.get("authenticated_key_id"), prompt_tokens, completion_tokens)
        self._notify_usage(gw, ctx, stored)
        return stored

    def _read_exact(self, length):
        buf = bytearray()
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(remaining)
            if not chunk:
                raise RequestError(400, "unexpected EOF while reading request body")
            buf.extend(chunk)
            remaining -= len(chunk)
        return bytes(buf)

    def _read_chunked_body(self, max_bytes=MAX_REQUEST_BYTES):
        out = bytearray()
        while True:
            size_line = self.rfile.readline(65536)
            if not size_line or not size_line.endswith(b"\n"):
                raise RequestError(400, "malformed chunked transfer encoding")
            raw_size = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(raw_size, 16)
            except ValueError:
                raise RequestError(400, "invalid chunk size in chunked request") from None
            if chunk_size < 0:
                raise RequestError(400, "invalid negative chunk size")
            if chunk_size == 0:
                for _ in range(_MAX_CHUNK_TRAILERS):
                    trailer = self.rfile.readline(8192)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                else:
                    raise RequestError(400, "excessive chunked trailer headers")
                break
            if len(out) + chunk_size > max_bytes:
                raise RequestError(413, "chunked request body exceeds maximum size")
            out.extend(self._read_exact(chunk_size))
            eol = self.rfile.readline(4)
            if eol not in (b"\r\n", b"\n"):
                raise RequestError(400, "malformed chunk terminator")
        return bytes(out)

    def _read_json_body(self, *, allow_empty=False):
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "Content-Type application/json is required")
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").strip().lower()
        content_encoding = (self.headers.get("Content-Encoding") or "identity").strip().lower()
        if content_encoding not in {"", "identity", "gzip", "x-gzip"}:
            raise RequestError(415, f"unsupported Content-Encoding: {content_encoding}")
        if transfer_encoding:
            if transfer_encoding != "chunked":
                raise RequestError(415, f"unsupported Transfer-Encoding: {transfer_encoding}")
            raw = self._read_chunked_body(MAX_REQUEST_BYTES)
        else:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                raise RequestError(413, "invalid request length")
            try:
                length = int(raw_len.strip())
            except ValueError:
                raise RequestError(400, "invalid Content-Length header") from None
            if allow_empty and length == 0:
                return {}
            if not 0 < length <= MAX_REQUEST_BYTES:
                raise RequestError(413, "invalid request length")
            raw = self._read_exact(length)
        if content_encoding in {"gzip", "x-gzip"}:
            if not raw and allow_empty:
                return {}
            raw = _gunzip_limited(raw, MAX_REQUEST_BYTES)
        if not raw:
            if allow_empty:
                return {}
            raise RequestError(400, "empty request body")
        return read_json(raw)

    def do_GET(self):
        with getattr(self.server, "gateway_request", nullcontext)():
            self._handle_get()

    def _handle_get(self):
        try:
            parsed = parse.urlsplit(self.path)
            if parsed.path == "/healthz":
                self.body(200, {"service": "avalon-model-gateway", "ok": True})
                return
            auth_info = self.auth()
            gw = self.server.gateway
            if parsed.path == "/v1/gateway/status":
                if self._admin_routes_disabled():
                    raise RequestError(404, "unknown model gateway route")
                if not auth_info.get("is_master"):
                    raise RequestError(403, "master gateway key required for status endpoint")
                self.body(200, gw.status_snapshot())
                return
            if parsed.path == "/v1/gateway/fingerprint":
                if not auth_info.get("is_master"):
                    raise RequestError(403, "master gateway key required for diagnostics")
                self.body(200, {"epoch": gw.probe_epoch, "nodes": [
                    {"alias": alias, "index": i, "name": target.name, "model": target.model,
                     "protocols": list(target.protocols), "input_rate": target.input_cost_per_mtok,
                     "output_rate": target.output_cost_per_mtok, "guard": pool.quality_guard}
                    for alias, pool in gw.pools.items() if not pool.paused and not pool.auto_synthesized
                    for i, target in enumerate(pool.upstreams)
                ]})
                return
            if parsed.path == "/v1/gateway/usage":
                if self._admin_routes_disabled():
                    raise RequestError(404, "unknown model gateway route")
                if not auth_info.get("is_master"):
                    raise RequestError(403, "master gateway key required for usage endpoint")
                qs = parse.parse_qs(parsed.query)
                limit = 50
                if "limit" in qs:
                    try:
                        limit = int(qs["limit"][0])
                    except ValueError:
                        raise RequestError(400, "limit must be an integer") from None
                alias_f = (qs.get("alias") or [None])[0]
                model_f = (qs.get("model") or [None])[0]
                agent_f = (qs.get("agent") or [None])[0]
                self.body(200, gw.usage_report(limit=limit, alias=alias_f, model=model_f, agent=agent_f,
                                               include_probes=qs.get("include_probes") != ["0"]))
                return
            if parsed.path == "/v1beta/models":
                aliases = gw.visible_aliases(auth_info, self.headers)
                self.body(200, {
                    "models": [
                        {
                            "name": f"models/{a}",
                            "displayName": a,
                            "supportedGenerationMethods": ["generateContent", "streamGenerateContent"],
                        }
                        for a in aliases
                    ]
                })
                return
            if parsed.path != "/v1/models":
                raise RequestError(404, "unknown model gateway route")
            aliases = gw.visible_aliases(auth_info, self.headers)
            self.body(200, {
                "object": "list",
                "has_more": False,
                "first_id": aliases[0] if aliases else None,
                "last_id": aliases[-1] if aliases else None,
                "data": [
                    {
                        "id": a, "type": "model", "object": "model", "owned_by": "relaydesk",
                        "display_name": a, "created": 0, "created_at": "1970-01-01T00:00:00Z",
                    }
                    for a in aliases
                ],
            })
        except RequestError as exc:
            self.fail(exc)

    def _handle_unrest(self, gw):
        body = self._read_json_body()
        if not isinstance(body, dict):
            raise RequestError(400, "unrest body must be a JSON object")
        if body.get("all") is True:
            cleared = gw.unrest_all()
            self.body(200, {"unrested": True, "all": True, "cleared": cleared})
            return
        alias = body.get("alias")
        if not isinstance(alias, str) or not alias:
            raise RequestError(400, "provide {\"all\": true} or {\"alias\": \"...\", \"upstream_index\": 0}")
        upstream_index = body.get("upstream_index")
        if upstream_index is not None and type(upstream_index) is not int:
            raise RequestError(400, "upstream_index must be an integer")
        try:
            cleared = gw.unrest(alias, upstream_index)
        except KeyError:
            raise RequestError(404, f"unknown route alias: {alias}") from None
        except ValueError as exc:
            raise RequestError(400, str(exc)) from None
        self.body(200, {
            "unrested": True,
            "all": False,
            "alias": alias,
            "upstream_index": upstream_index,
            "cleared": cleared,
        })

    def do_POST(self):
        with getattr(self.server, "gateway_request", nullcontext)():
            self._handle_post()

    def _handle_post(self):
        self.quality = None
        started = False
        gw = self.server.gateway
        ctx = None
        decision = None
        last_target = None
        last_hops = 0
        try:
            auth_info = self.auth()
            path = parse.urlsplit(self.path)
            if path.path == "/v1/gateway/reload":
                if self._admin_routes_disabled():
                    raise RequestError(404, "unknown model gateway route")
                if not auth_info.get("is_master"):
                    raise RequestError(403, "master gateway key required for reload endpoint")
                reloader = getattr(self.server, "reload_config", None)
                if not callable(reloader):
                    raise RequestError(409, "gateway was not started with a reloadable config path")
                try:
                    reloader()
                except _ReloadBusy:
                    raise
                except OSError:
                    raise RequestError(400, "reload failed: configuration file unreadable") from None
                except ValueError as exc:
                    safe_msg = _scrub_secret_text(exc, getattr(gw, "_secret_values", ()))[:160]
                    raise RequestError(400, f"reload failed: {safe_msg}") from None
                except Exception:
                    raise RequestError(500, "reload failed: could not initialize gateway") from None
                self.body(200, {"reloaded": True, "routes": list(self.server.gateway.routes)})
                return
            if path.path == "/v1/gateway/unrest":
                if self._admin_routes_disabled():
                    raise RequestError(404, "unknown model gateway route")
                if not auth_info.get("is_master"):
                    raise RequestError(403, "master gateway key required for unrest endpoint")
                self._handle_unrest(gw)
                return

            gemini_match = GEMINI_PATH_RE.match(path.path)
            gemini_model = None
            gemini_stream = False
            if gemini_match:
                protocol = "gemini"
                gemini_model = parse.unquote(gemini_match.group(1))
                try:
                    validate_model_id(gemini_model)
                except ValueError:
                    raise RequestError(400, "invalid Gemini model ID") from None
                gemini_stream = gemini_match.group(2) == "streamGenerateContent"
            else:
                protocol = PATHS.get(path.path)
            if not protocol:
                raise RequestError(404, "unknown model gateway route")

            payload = self._read_json_body()
            if not isinstance(payload, dict):
                raise RequestError(400, "request payload must be a JSON object")
            if protocol == "gemini":
                payload = dict(payload)
                payload["model"] = gemini_model
                payload["stream"] = gemini_stream
            elif not isinstance(payload.get("model"), str):
                raise RequestError(400, "a model alias is required")

            headers_dict = dict(self.headers.items())
            rt_id, ho_id = extract_correlation_headers(headers_dict)
            effective_agent = (
                auth_info["agent_id"]
                if (not auth_info.get("is_master") and auth_info.get("agent_id"))
                else extract_agent_name(headers_dict)
            )
            ctx = PluginContext(
                protocol=protocol,
                requested_model=payload["model"],
                headers=headers_dict,
                query=path.query,
                agent=effective_agent,
                roundtable_id=rt_id,
                handoff_id=ho_id,
            )
            ctx.metadata["authenticated_agent"] = auth_info.get("agent_id")
            ctx.metadata["authenticated_key_id"] = auth_info.get("key_id")
            ctx.metadata["key_rpm_limit"] = auth_info.get("rpm_limit")
            ctx.metadata["key_daily_token_limit"] = auth_info.get("daily_token_limit")

            requested = payload["model"]
            credentials = (*gw._quality_secrets, *_extract_auth_candidates(self.headers))
            self.quality = model_quality.Observation(payload, self.headers, protocol, credentials, query=path.query)
            is_group = requested in gw.route_groups
            probe = self.headers.get("X-Avalon-Probe")
            if probe is not None:
                if not auth_info.get("is_master"):
                    raise RequestError(403, "master gateway key required for diagnostics")
                epoch, _, node = probe.partition(".")
                if (epoch != gw.probe_epoch or is_group or requested not in gw.pools
                        or gw.pools[requested].auto_synthesized or not re.fullmatch(r"[0-9]{1,5}", node)):
                    raise RequestError(409, "diagnostic route has changed")
                probe_index = int(node)
                self.quality.data["probe"] = True
            # Built-in routing hooks only rewrite the model alias. Avoid re-serializing a large
            # conversation twice unless an extension can actually change the messages.
            custom_routing = any(getattr(type(p), "before_route", None) not in
                                 (GatewayPlugin.before_route, ModelRewritePlugin.before_route) for p in gw.plugins)
            if custom_routing and (gw._strict_quality or probe is not None):
                self.quality.before_route(payload)
            if is_group:
                decision = route_groups.Decision(requested, gw.route_groups[requested], protocol,
                                                 payload.get("stream") is True)
            for plugin in gw.plugins:
                try:
                    payload = plugin.before_route(ctx, payload)
                except PluginError as exc:
                    raise RequestError(exc.status, str(exc)) from None
                rewritten = payload.get("model")
                if rewritten != requested and (is_group or rewritten in gw.route_groups):
                    if decision:
                        decision.stage = "redirect"
                    raise RequestError(403, "route group redirects are not allowed")

            alias = payload.get("model")
            if not isinstance(alias, str):
                raise RequestError(400, "a model alias is required")
            native_required = None
            if is_group:
                alias, prefer_upstream, native_required = gw._group_member(
                    alias, auth_info, protocol, payload, self.headers, path.query, decision
                )
                payload = payload | {"model": alias}
            else:
                try:
                    alias, prefer_upstream = gw.router.evaluate_rules(alias, payload, headers_dict, agent=effective_agent)
                except RoutePausedError as exc:
                    raise RequestError(503, str(exc)) from None
            if not gw.is_alias_allowed(auth_info, alias):
                raise RequestError(403, f"gateway key is not permitted for model alias: {alias}")
            if alias not in gw.pools:
                raise RequestError(404, "model alias not configured")
            ctx.alias = alias
            if not is_group:
                gw.check_key_budget(auth_info)
            pool = gw.pools[alias]
            self.quality.protect(probe is not None or pool.quality_guard == "strict" or
                                 (requested in gw.pools and gw.pools[requested].quality_guard == "strict"))
            if custom_routing:
                self.quality.check_route(payload, self.headers)
            if self.quality.native_required():
                native_required = "messages" if protocol == "count" else protocol
            if probe is not None:
                # Never rotate a production session or mix a second node into a measurement.
                if (requested != alias or pool.paused or probe_index >= len(pool.upstreams)
                        or protocol not in pool.upstreams[probe_index].protocols):
                    raise RequestError(409, "diagnostic route has changed")
                candidates = [(probe_index, pool.upstreams[probe_index])]
            else:
                try:
                    candidates = gw._ordered_upstreams(
                        alias, payload, headers_dict, prefer_upstream=prefer_upstream, native_required=native_required
                    )
                except RoutePausedError as exc:
                    raise RequestError(503, str(exc)) from None
            if native_required and not candidates:
                if decision:
                    decision.stage = "native_required"
                if self.quality.strict:
                    self.quality.block_native()
                    raise RequestError(422, "quality guard: original protocol required for protected controls or history")
                raise RequestError(422, "no compatible upstream for the selected group member")
            for plugin in gw.plugins:
                try:
                    candidates = plugin.on_select_upstream(ctx, candidates)
                except PluginError as exc:
                    raise RequestError(exc.status, str(exc)) from None
            if is_group:
                if any(not 0 <= i < len(pool.upstreams) or pool.upstreams[i] is not t for i, t in candidates):
                    decision.stage = "redirect"
                    raise RequestError(403, "route group redirects are not allowed")
                if native_required and candidates:
                    candidates = [(i, t) for i, t in candidates if native_required in t.protocols]
                    if not candidates:
                        decision.stage = "native_required"
                        if self.quality.strict:
                            self.quality.block_native()
                        raise RequestError(422, "no compatible upstream for the selected group member")
            if probe is not None and (len(candidates) != 1 or candidates[0][0] != probe_index
                                      or candidates[0][1] is not pool.upstreams[probe_index]):
                raise RequestError(409, "diagnostic route has changed")
            if self.quality.strict:
                candidates = [(i, t) for i, t in candidates if 0 <= i < len(pool.upstreams)
                              and pool.upstreams[i] is t and (not native_required or native_required in t.protocols)]
                if not candidates:
                    self.quality.block_native()
                    raise RequestError(422, "quality guard: no lossless upstream")
            if not candidates:
                raise RequestError(503, "no upstream candidates available")

            # Run privacy scanning/masking once outside the failover loop so switching upstreams
            # never double-scans, double-counts hits, or forwards unmasked material on retry.
            sanitized_payload = payload
            if decision:
                decision.stage = "plugin"
            has_privacy_plugin = False
            for plugin in gw.plugins:
                if isinstance(plugin, PrivacyGuardPlugin):
                    has_privacy_plugin = True
                    try:
                        _, sanitized_payload = plugin.before_upstream(ctx, {}, sanitized_payload)
                    except PluginError as exc:
                        raise RequestError(exc.status, str(exc)) from None
            if has_privacy_plugin:
                ctx.metadata["_gateway_privacy_applied"] = True

            self.quality.after_mask(sanitized_payload, self.headers, next(
                (p.mode for p in gw.plugins if isinstance(p, PrivacyGuardPlugin)), "off"))
            last_error = None
            failover_deadline = ctx.started_at + FAILOVER_DEADLINE_SECONDS
            for attempt, (idx, target) in enumerate(candidates):
                if attempt and self.quality.block_nonportable_retry():
                    raise RequestError(422, "quality guard: history belongs to the previous upstream")
                if attempt > 0 and time.monotonic() >= failover_deadline:
                    raise RequestError(504, "upstream failover deadline exceeded")
                last_target = target
                last_hops = attempt
                ctx.upstream_index = idx
                ctx.upstream_name = target.name
                ctx.failover_hops = attempt
                ctx.metadata.pop("stripped_fields", None)
                attempt_payload = (
                    strip_foreign_thinking_signatures(sanitized_payload, protocol) if attempt > 0 else sanitized_payload
                )
                if decision:
                    decision.stage = "prepare"
                dest, translated = gw.prepare_for_target(
                    protocol, attempt_payload, self.headers, target, query=path.query, ctx=ctx, quality=self.quality
                )
                native_proto = ctx.metadata.get("native_protocol")
                stripped_list = ctx.metadata.get("stripped_fields") or []
                response_extra_headers = (
                    {"X-Avalon-Stripped-Fields": ", ".join(stripped_list)} if stripped_list else None
                )
                base_host = parse.urlsplit(dest.full_url).hostname
                handlers = [NoRedirect(), PinnedHTTPSHandler(allow_private=gw.allow_private_upstreams)]
                if local(base_host) or (gw.allow_private_network and is_private_or_loopback_host(base_host)):
                    handlers.append(request.ProxyHandler({}))
                opener = request.build_opener(*handlers)
                gw.router.acquire(alias, idx)
                try:
                    req_timeout = min(120.0, max(5.0, failover_deadline - time.monotonic()))
                    if decision:
                        decision.stage = "upstream"
                        decision.attempts += 1
                        decision.native = native_proto if native_proto in SUPPORTED_PROTOCOLS else ""
                    self.quality.sent(idx)
                    with closing(opener.open(dest, timeout=req_timeout)) as response:
                        self.quality.data["network"] = model_quality.network_path(dest, local(base_host))
                        gw.record_upstream_headers(target, alias, response.headers)
                        if probe is None:
                            gw.router.record_success(alias, idx, payload=payload, headers=headers_dict)
                        stream = bool(payload.get("stream"))
                        if stream and not translated:
                            if response.headers.get_content_type() != "text/event-stream":
                                raise RequestError(502, "provider did not return the requested event stream")
                            if decision:
                                decision.stage = "stream"
                            tracker = StreamUsageTracker(protocol, ctx.started_at, observer=self.quality.observe)
                            stream_status, started, stream_error = self._relay_native_stream(gw, ctx, response, response_extra_headers, tracker)
                            stats = tracker.finish()
                            self.quality.data["stream_complete"] = tracker.terminal
                            if stream_status == 499:
                                if decision:
                                    decision.stage = "disconnected"
                                stream_error = "client disconnected during stream"
                            elif tracker.abort_reason:
                                stream_status = 502
                                stream_error = "upstream stream interrupted: " + tracker.abort_reason
                            elif tracker.failed:
                                if decision:
                                    decision.stage = "stream_error"
                                stream_status = 502
                                stream_error = "provider reported an error during stream"
                            ctx.status = stream_status
                            if probe is None:
                                gw.router.record_metrics(
                                    alias, idx,
                                    ttft_ms=stats["ttft_ms"], tps=stats["tps"], latency_ms=stats["latency_ms"],
                                )
                            if stream_status == 200:
                                self._notify_success(gw, ctx, {"streamed": True})
                            else:
                                self._notify_error(gw, ctx, stream_status, stream_error)
                            self._record_usage(gw, ctx, target, decision=decision, status=stream_status,
                                               failover_hops=attempt, **stats)
                            if stream_status != 200:
                                if started:
                                    self.close_connection = True
                                else:
                                    self.fail(RequestError(stream_status, stream_error))
                            return

                        raw = response.read(LIMIT + 1)
                        if len(raw) > LIMIT:
                            raise RequestError(502, "provider response exceeds limit")
                        try:
                            result = read_json(raw)
                            self.quality.observe(result)
                            if translated:
                                result = response_for(protocol, payload["model"], result, source_protocol=native_proto)
                        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
                            raise RequestError(502, "provider result cannot be represented in the client protocol") from None
                        ctx.status = 200
                        result = self._notify_success(gw, ctx, result)
                        latency_ms = max(0.0, (time.monotonic() - ctx.started_at) * 1000.0)
                        p_tok, c_tok, cached_tok = extract_usage_from_response(protocol, result)
                        tps = (c_tok / max(latency_ms / 1000.0, 0.001)) if c_tok > 0 else 0.0
                        if probe is None:
                            gw.router.record_metrics(alias, idx, ttft_ms=latency_ms, tps=tps, latency_ms=latency_ms)
                        self._record_usage(
                            gw, ctx, target,
                            decision=decision,
                            status=200,
                            prompt_tokens=p_tok,
                            completion_tokens=c_tok,
                            cached_tokens=cached_tok,
                            ttft_ms=latency_ms,
                            tps=tps,
                            latency_ms=latency_ms,
                            failover_hops=attempt,
                        )
                        started = True
                        try:
                            if not stream:
                                self.body(200, result, extra_headers=response_extra_headers)
                                return
                            self.headers_for(200, "text/event-stream", extra_headers=response_extra_headers)
                            include_usage = (payload.get("stream_options") or {}).get("include_usage", False)
                            for chunk in sse(protocol, result, include_usage):
                                emitted = self._run_stream_plugins(gw, ctx, chunk)
                                if emitted:
                                    self.wfile.write(emitted)
                                    self.wfile.flush()
                            tail = self._run_stream_plugins(gw, ctx, b"")
                            if tail:
                                self.wfile.write(tail)
                                self.wfile.flush()
                        except (HTTPException, OSError):
                            if decision:
                                decision.stage = "disconnected"
                            return
                        return
                except error.HTTPError as exc:
                    err_headers = exc.headers
                    gw.record_upstream_headers(target, alias, err_headers)
                    exc.close()
                    code = exc.code if 400 <= exc.code < 600 else 502
                    if probe is None and code in pool.retry_statuses:
                        gw.mark_cooldown(alias, idx, headers=err_headers)
                    if not started and len(candidates) > 1 and attempt + 1 < len(candidates) and code in pool.retry_statuses:
                        gw.record_failover()
                        self._notify_error(gw, ctx, code, f"failover after HTTP {code}")
                        last_error = RequestError(code, "upstream API returned HTTP " + str(code))
                        continue
                    raise RequestError(code, "upstream API returned HTTP " + str(code)) from None
                except (HTTPException, OSError):
                    if started or ctx.usage:
                        # A late close error cannot undo a response or replay a billed request.
                        return
                    if attempt + 1 < len(candidates):
                        gw.mark_cooldown(alias, idx)
                        gw.record_failover()
                        self._notify_error(gw, ctx, 502, "failover after connection error")
                        last_error = RequestError(502, "could not reach upstream API")
                        continue
                    raise RequestError(502, "could not reach upstream API") from None
                finally:
                    gw.router.release(alias, idx)
            if last_error:
                raise last_error
        except (RequestError, PluginError) as exc:
            if ctx is not None and not ctx.usage:
                ctx.status = exc.status
                self._notify_error(gw, ctx, exc.status, str(exc))
                latency_ms = max(0.0, (time.monotonic() - ctx.started_at) * 1000.0)
                self._record_usage(gw, ctx, last_target, status=exc.status, latency_ms=latency_ms,
                                   failover_hops=last_hops, decision=decision)
            if not started:
                self.fail(exc)
        except (ValueError, TypeError, KeyError, RecursionError):
            if ctx is not None and not ctx.usage:
                ctx.status = 400
                self._notify_error(gw, ctx, 400, "invalid model request")
                latency_ms = max(0.0, (time.monotonic() - ctx.started_at) * 1000.0)
                self._record_usage(gw, ctx, last_target, status=400, latency_ms=latency_ms,
                                   failover_hops=last_hops, decision=decision)
            if not started:
                self.fail(RequestError(400, "invalid model request"))
        finally:
            if decision:
                # Never retry, touch budgets or write usage for observability.
                record = decision.finish()
                with gw._group_lock:
                    gw._group_decisions.appendleft(record)


def _infer_allowances_state(config_path, config):
    usage_db = config.get("usage_db") if isinstance(config, dict) else None
    if isinstance(usage_db, str) and usage_db.strip():
        p = Path(usage_db)
        if not p.is_absolute():
            base = config_path.parent.parent if config_path.parent.name == "model-profiles" else config_path.parent
            p = base / p
        return p.resolve().parent
    if config_path.parent.name == "model-profiles":
        return config_path.parent.parent
    if config_path.parent.name == ".relay":
        return config_path.parent
    return None


def _apply_cli_network_overrides(cfg_data, *, cli_host=None, cli_allow_private=False):
    merged = dict(cfg_data)
    if cli_allow_private:
        merged["allow_private_network"] = True
    if cli_host is not None:
        merged["host"] = cli_host
    return merged


def _watch_reloads(reloader, trigger, stopping):
    """Coalesce SIGHUPs and retry a busy gateway without holding up its handlers."""
    while not stopping.is_set():
        trigger.wait()
        trigger.clear()
        if stopping.is_set():
            return
        try:
            reloader.reload()
        except _ReloadBusy:
            if not stopping.wait(0.5):
                trigger.set()
        except Exception:
            # A bad config or plugin must leave the old gateway serving until the next SIGHUP.
            continue


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--host", default=None, type=str)
    parser.add_argument("--port", default=None, type=int)
    parser.add_argument("--allow-private-network", action="store_true", default=False)
    parser.add_argument(
        "--disable-external-plugins",
        action="store_true",
        help="Forbid loading external Python plugin modules via importlib.",
    )
    parser.add_argument(
        "--disable-admin-routes",
        action="store_true",
        help="Disable /v1/gateway/{status,usage,reload,unrest} admin routes (return 404).",
    )
    parser.add_argument(
        "--unix-socket",
        type=Path,
        default=None,
        help="Listen on a POSIX Unix domain socket instead of a TCP port (Linux/macOS).",
    )
    args = parser.parse_args(argv)
    if args.unix_socket is not None and (os.name == "nt" or not hasattr(socket, "AF_UNIX")):
        parser.exit(2, "error: --unix-socket is only supported on POSIX (Linux/macOS) platforms\n")
    config_path = args.config.resolve()
    profile_dir = config_path.parent
    raw_cfg = read_json(config_path.read_bytes())
    cfg_data = _apply_cli_network_overrides(
        raw_cfg,
        cli_host=args.host,
        cli_allow_private=bool(args.allow_private_network),
    )
    allowances_state = _infer_allowances_state(config_path, cfg_data)
    gateway = Gateway(
        cfg_data,
        os.environ,
        allowances_state=allowances_state,
        profile_dir=profile_dir,
        disable_external_plugins=args.disable_external_plugins,
        disable_admin_routes=args.disable_admin_routes,
    )
    listen_host = gateway.host
    listen_port = args.port if args.port is not None else gateway.port
    if type(listen_port) is not int or not 0 <= listen_port <= 65535:
        gateway.close()
        raise ValueError("port must be an integer between 0 and 65535")

    try:
        lock = nullcontext() if args.unix_socket is not None else service_port_lock(allowances_state, "model-gateway", listen_port)
        with lock:
            server_context = (UnixThreadingHTTPServer(args.unix_socket, Handler) if args.unix_socket is not None
                              else GatewayHTTPServer((listen_host, listen_port), Handler))
            with server_context as server:
                server.disable_admin_routes = args.disable_admin_routes
                server.gateway = gateway

                def build_gateway():
                    fresh_cfg = _apply_cli_network_overrides(
                        read_json(config_path.read_bytes()),
                        cli_host=args.host,
                        cli_allow_private=bool(args.allow_private_network),
                    )
                    return Gateway(
                        fresh_cfg,
                        os.environ,
                        allowances_state=_infer_allowances_state(config_path, fresh_cfg),
                        profile_dir=profile_dir,
                        disable_external_plugins=args.disable_external_plugins,
                        disable_admin_routes=args.disable_admin_routes,
                    )

                reloader = _GatewayReloader(server, build_gateway)
                stop_watchers = threading.Event()
                reload_trigger = threading.Event()
                shutdown_trigger = threading.Event()
                prev_handlers = {}

                def _shutdown_watcher():
                    shutdown_trigger.wait()
                    if not stop_watchers.is_set():
                        try:
                            server.shutdown()
                        except Exception:
                            pass

                threading.Thread(target=_shutdown_watcher, daemon=True).start()
                if threading.current_thread() is threading.main_thread():
                    for sig_name in ("SIGTERM", "SIGINT"):
                        sig_obj = getattr(signal, sig_name, None)
                        if sig_obj is None:
                            continue
                        try:
                            prev_handlers[sig_obj] = signal.getsignal(sig_obj)
                            signal.signal(sig_obj, lambda *_: shutdown_trigger.set())
                        except (OSError, ValueError):
                            pass

                if hasattr(signal, "SIGHUP"):
                    threading.Thread(
                        target=_watch_reloads, args=(reloader, reload_trigger, stop_watchers), daemon=True
                    ).start()
                    if threading.current_thread() is threading.main_thread():
                        try:
                            prev_handlers[signal.SIGHUP] = signal.getsignal(signal.SIGHUP)
                            signal.signal(signal.SIGHUP, lambda *_: reload_trigger.set())
                        except (OSError, ValueError):
                            pass
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    reloader.stop()
                    stop_watchers.set()
                    reload_trigger.set()
                    shutdown_trigger.set()
                    for sig_obj, prev in prev_handlers.items():
                        try:
                            signal.signal(sig_obj, prev)
                        except (OSError, ValueError):
                            pass
                    active_gw = getattr(server, "gateway", None)
                    if active_gw is not None:
                        active_gw.close()
    finally:
        gateway.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, OwnerBusy) as exc:
        raise SystemExit(str(exc)) from None
