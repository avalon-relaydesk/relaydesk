"""Bounded, read-only Streamable HTTP discovery. No SDK transport, shell or tool dispatcher."""

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from .federation_endpoints import FORBIDDEN_LOOPBACK_PORTS, validate_external_host_ssrf
from .gateway_changes import contains_credential
from .gateway_profiles import _invalid, _unique
from .public_text import PRIVATE_MATERIAL
from .store import Fault

_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2026-07-28")
_DEADLINE = 7.0
_MAX_BODY = 256 * 1024
_MAX_TOOLS = 128
_SLOTS = threading.BoundedSemaphore(3)
_PATH = re.compile(r"(?:/[A-Za-z0-9][A-Za-z0-9._~-]{0,47}){0,6}/mcp/?")
_DNS = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_PRIVATE = re.compile(r"(?i)(?:^|[./_-])(?:avk[_-]|avm[_-]|sk-|gh[pousr]_|github_pat_|eyJ)[\w.-]{5,}|[a-z0-9]{40,}")


def sensitive(text):
    return bool(_PRIVATE.search(text) or PRIVATE_MATERIAL.search(text) or contains_credential(text))


def endpoint(raw, reserved=()):
    """Canonical syntax check only. Validation never makes DNS or HTTP requests."""
    try:
        if (not isinstance(raw, str) or not raw.isascii() or len(raw) > 384
                or re.search(r"[\s\x00-\x1f\x7f%\\@?#]", raw) or sensitive(raw)):
            raise ValueError
        url = urlsplit(raw)
        host, port = url.hostname, url.port
        if not host or not _PATH.fullmatch(url.path) or url.netloc.endswith(":"):
            raise ValueError
        if url.scheme == "http" and host in {"127.0.0.1", "::1", "localhost"}:
            if not port or port < 1024 or port in FORBIDDEN_LOOPBACK_PORTS or port in reserved:
                raise ValueError
            literal = "[::1]" if host == "::1" else "127.0.0.1"
            canonical = f"http://{literal}:{port}"
            if url.netloc.lower() != (f"localhost:{port}" if host == "localhost" else canonical[7:]):
                raise ValueError
        elif url.scheme == "https" and port in (443, None) and len(host) <= 253 and _DNS.fullmatch(host):
            if url.netloc.lower() not in {host, f"{host}:443"} or host.endswith((".local", ".lan", ".home.arpa")):
                raise ValueError
            validate_external_host_ssrf(host, 443, allow_loopback=False, allow_private_ip=False, resolve_dns=False)
            canonical = "https://" + host
        else:
            raise ValueError
        return canonical + url.path
    except (ValueError, UnicodeError):
        raise Fault(400, "请填写不含凭据和查询参数的公网 HTTPS 或本机回环 HTTP 地址，路径以 /mcp 结尾。") from None


def token_variable(item):
    if not item["auth"]:
        return ""
    # An edited address must never inherit the token for another service.
    key = hashlib.sha256((item["id"] + "\n" + item["url"]).encode()).hexdigest()[:24]
    return "AVALON_MCP_" + key.upper()


def visible_name(name):
    return isinstance(name, str) and bool(_NAME.fullmatch(name)) and not sensitive(name)


class _Failure(Exception):
    pass


def _address(url):
    if url.scheme == "http":
        return url.hostname
    addresses = socket.getaddrinfo(url.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses:
        raise _Failure("offline")
    for entry in addresses:
        ip = ipaddress.ip_address(entry[4][0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified
                or getattr(ip, "scope_id", None) or getattr(ip, "ipv4_mapped", None)
                or getattr(ip, "sixtofour", None) or getattr(ip, "teredo", None)
                or ip in ipaddress.ip_network("64:ff9b::/96")):
            raise _Failure("blocked")
    return addresses[0][4][0]


def _dial(address, timeout):
    """Never ask a proxy or a second resolver to interpret the vetted destination."""
    ip, port = address
    sock = socket.socket(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect((ip, port))
        return sock
    except BaseException:
        sock.close()
        raise


def _rpc(data, request_id):
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
    if not isinstance(obj, dict) or obj.get("jsonrpc") != "2.0":
        raise _Failure("invalid")
    if "id" not in obj and str(obj.get("method", "")).startswith("notifications/"):
        return None
    if (type(obj.get("id")) is not int or obj["id"] != request_id or "method" in obj
            or "error" in obj or not isinstance(obj.get("result"), dict)):
        raise _Failure("invalid")
    return obj["result"]


def _result(response, request_id):
    media = response.headers.get_content_type()
    if response.getheader("Content-Encoding", "identity").lower() != "identity":
        raise _Failure("invalid")
    if media == "application/json":
        body = response.read(_MAX_BODY + 1)
        if len(body) <= _MAX_BODY:
            result = _rpc(body, request_id)
            if result is not None:
                return result
    elif media == "text/event-stream":
        size, parts = 0, []
        while size < _MAX_BODY:
            line = response.readline(_MAX_BODY - size + 1)
            size += len(line)
            if size > _MAX_BODY:
                break
            if line.startswith(b"data:"):
                parts.append(line[5:].strip())
            if not line.strip() and parts:
                result = _rpc(b"\n".join(parts), request_id)
                if result is not None:
                    return result
                parts.clear()
            if not line:
                break
    raise _Failure("invalid")


class _Probe:
    def __init__(self, item):
        self.item = item
        self.url = urlsplit(item["url"])
        self.deadline = time.monotonic() + _DEADLINE
        self.session = self.token = self.version = ""
        self.sock = None
        self.outcome = {"status": "offline"}

    def _timeout(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise _Failure("timeout")
        return min(left, 2.5)

    def _post(self, method, params, request_id=None):
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            body["id"] = request_id
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Connection": "close"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        host, port = self.url.hostname, self.url.port or 443
        # Connect to the one vetted IP. Keep the logical hostname for SNI, certificate checks and Host.
        conn = http.client.HTTPConnection(host, port, timeout=self._timeout())
        try:
            self.sock = conn.sock = _dial((self.ip, port), timeout=self._timeout())
            if self.url.scheme == "https":
                self.sock = conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=host)
            self.sock.settimeout(self._timeout())
            conn.request("POST", self.url.path, json.dumps(body).encode("utf-8"), headers)
            with conn.getresponse() as response:
                if response.status in (401, 403):
                    raise _Failure("denied")
                if response.status in (404, 410):
                    raise _Failure("expired")
                if 300 <= response.status < 400:
                    raise _Failure("blocked")
                if request_id is None and response.status in (202, 204):
                    return
                if response.status != 200 or request_id is None:
                    raise _Failure("invalid")
                session = response.getheader("Mcp-Session-Id")
                if session is not None:
                    if not re.fullmatch(r"[!-~]{1,192}", session) or (request_id != 1 and session != self.session):
                        raise _Failure("invalid")
                    self.session = session
                return _result(response, request_id)
        finally:
            conn.close()
            self.sock = None

    def discover(self):
        if self.item["auth"]:
            self.token = os.environ.get(token_variable(self.item), "")
            if self.url.scheme != "https" or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,2048}={0,2}", self.token):
                raise _Failure("missing_token")
        self.ip = _address(self.url)
        hello = self._post("initialize", {"protocolVersion": _PROTOCOLS[0], "capabilities": {},
                                          "clientInfo": {"name": "Avalon", "version": "1.0"}}, 1)
        self.version = hello.get("protocolVersion")
        caps = hello.get("capabilities")
        if self.version not in _PROTOCOLS or not isinstance(caps, dict):
            raise _Failure("invalid")
        self._post("notifications/initialized", {})
        result = {"status": "ok", "protocol": self.version, "tools": [], "hidden": 0}
        if "tools" not in caps:
            return result
        if not isinstance(caps["tools"], dict):
            raise _Failure("invalid")
        cursor, seen, names = None, set(), set()
        for index in range(4):
            page = self._post("tools/list", {"cursor": cursor} if cursor else {}, index + 2)
            tools = page.get("tools")
            if not isinstance(tools, list) or len(names) + len(tools) > _MAX_TOOLS:
                raise _Failure("invalid")
            for tool in tools:
                name = tool.get("name") if isinstance(tool, dict) else None
                if not isinstance(name, str) or not name or name in names:
                    raise _Failure("invalid")
                names.add(name)
                if visible_name(name) and not any(s and s in name for s in (self.token, self.session, cursor)):
                    result["tools"].append(name)
                else:
                    result["hidden"] += 1
            cursor = page.get("nextCursor")
            if cursor is None:
                return result
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024 or cursor in seen:
                raise _Failure("invalid")
            seen.add(cursor)
        raise _Failure("invalid")

    def run(self):
        try:
            self.outcome = self.discover()
        except _Failure as exc:
            self.outcome = {"status": exc.args[0]}
        except TimeoutError:
            self.outcome = {"status": "timeout"}
        except (OSError, http.client.HTTPException):
            self.outcome = {"status": "offline"}
        except (ValueError, TypeError, RecursionError, OverflowError):
            self.outcome = {"status": "invalid"}
        finally:
            _SLOTS.release()


def check(item):
    """Bound the entire handshake, including DNS and servers trickling individual bytes."""
    if endpoint(item.get("url")) != item["url"]:
        raise Fault(400, "请重新保存标准格式的实例地址。")
    if not _SLOTS.acquire(blocking=False):
        raise Fault(429, "检查请求正在进行，请稍后再试。")
    try:
        probe = _Probe(item)
        worker = threading.Thread(target=probe.run, daemon=True)
        worker.start()
    except Exception:
        _SLOTS.release()
        raise Fault(503, "暂时无法检查实例，请稍后再试。") from None
    worker.join(_DEADLINE)
    if worker.is_alive():
        sock = probe.sock
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return {"status": "timeout"}
    return probe.outcome
