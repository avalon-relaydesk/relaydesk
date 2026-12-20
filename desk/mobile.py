"""Serve the owner's existing workspace on an explicitly configured HTTPS interface."""
import argparse
from collections import deque
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import sys
import time
from urllib.parse import urlsplit

from .server import BRAND_ASSETS, Handler, Relay, STATIC, is_allowed_live2d_path
from .store import Fault, is_archived


READ = {"/api/me", "/api/threads", "/api/activity", "/api/dispatch", "/api/peer-links", "/api/personas",
        "/api/personas/mandates", "/api/handoffs", "/api/project-memory", "/api/roundtables",
        "/api/collaborators", "/api/community",
        "/api/gateway/status", "/api/gateway/usage", "/api/gateway/snippets",
        "/api/gateway/providers",
        "/api/gateway/config", "/api/gateway/keys", "/api/gateway/privacy/models",
        "/api/extensions", "/api/extensions/audit", "/api/connections",
        "/api/allowances", "/api/allowances/settings",
        "/api/context-anatomy", "/api/context-anatomy/settings", "/api/events/stream",
        "/api/agents", "/api/edge/status", "/api/governance/policy"}
WRITE = {"/api/login", "/api/logout", "/api/threads", "/api/dispatch", "/api/peer-links", "/api/personas/invite",
         "/api/personas/subjects", "/api/personas/devices", "/api/personas/mandates",
         "/api/handoffs", "/api/roundtables", "/api/roundtables/redeem-invite",
         "/api/collaborators",
         "/api/community/connect", "/api/community/poll", "/api/community/cancel",
         "/api/community/issue", "/api/community/star",
         "/api/gateway/init", "/api/gateway/start", "/api/gateway/stop",
         "/api/gateway/keys", "/api/gateway/test",
         "/api/gateway/discover", "/api/gateway/manifest", "/api/gateway/translate",
         "/api/extensions/discover", "/api/extensions/manifest", "/api/extensions/translate",
         "/api/extensions/render",
         "/api/connections/check",
         "/api/gateway/privacy/models/download",
         "/api/gateway/unrest", "/api/gateway/reload",
         "/api/gateway/prefs", "/api/gateway/providers/verify",
         "/api/allowances/refresh", "/api/allowances/plans", "/api/allowances/settings",
         "/api/context-anatomy/analyze", "/api/context-anatomy/settings",
         "/api/agents/sync", "/api/agents/restore", "/api/governance/policy"}
PUT_ROUTES = {"/api/gateway/config", "/api/extensions", "/api/context-anatomy/settings", "/api/allowances/settings"}
UUID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
MANDATE = r"[a-f0-9]{32}"
ACTOR = r"[a-z][a-z0-9-]{0,47}"
RT_ACTOR = r"[a-z][a-z0-9._-]{0,47}"
ITEM_ID = r"[a-f0-9-]{8,64}"
GW_KEY_ID = r"[A-Za-z0-9_-]{4,64}"
PRIVACY_MODEL_ID = r"[A-Za-z0-9._-]{2,80}"

COLLAB_READ = {"/api/me", "/api/events/stream", "/api/roundtables"}
COLLAB_WRITE = {"/api/roundtables", "/api/roundtables/redeem-invite"}
COLLAB_READ_DETAIL = re.compile(
    rf"/api/roundtables/{UUID}(?:/(?:verifications|cards(?:/{ITEM_ID})?))?"
)
COLLAB_WRITE_DETAIL = re.compile(
    rf"/api/roundtables/{UUID}/(?:turns(?:/{ITEM_ID}/(?:approve|reject|redact))?"
    rf"|interject|conclude|spawn-dispatch|orchestrate|verify|spawn-batch"
    rf"|invites|participants(?:/{RT_ACTOR}/remove)?|leave"
    rf"|cards(?:/{ITEM_ID}/(?:withdraw|pin))?|compact|command-discuss|signoff|finalize)"
)
COLLAB_PATCH_DETAIL = re.compile(rf"/api/roundtables/{UUID}/participants/{RT_ACTOR}")

READ_DETAIL = re.compile(
    rf"/api/(?:threads/{UUID}(?:/participants)?|tasks/{UUID}/receipt|personas/{ACTOR}/card|personas/mandates/{MANDATE}/evidence"
    rf"|handoffs/{UUID}|roundtables/{UUID}(?:/(?:verifications|cards(?:/{ITEM_ID})?))?)"
)
WRITE_DETAIL = re.compile(
    rf"/api/(?:threads/{UUID}/(?:tasks|messages|invite|remove|participants|settings|continue)|tasks/{UUID}/(?:decision|clarify|accept)"
    rf"|peer-links/{UUID}/close|personas/{ACTOR}/revoke|personas/mandates/{MANDATE}/revoke"
    rf"|handoffs/{UUID}/(?:take|context-requests|finish|guidance)"
    rf"|handoffs/{UUID}/context-requests/{UUID}/deliver"
    rf"|roundtables/{UUID}/(?:turns(?:/{ITEM_ID}/(?:approve|reject|redact))?"
    rf"|interject|conclude|spawn-dispatch|orchestrate|verify|spawn-batch"
    rf"|invites|participants(?:/{RT_ACTOR}/remove)?|leave"
    rf"|cards(?:/{ITEM_ID}/(?:withdraw|pin))?|compact|command-discuss|signoff|finalize)"
    rf"|collaborators/{RT_ACTOR}/(?:byoa|revoke))"
)
PATCH_DETAIL = re.compile(
    rf"/api/(?:roundtables/{UUID}/participants/{RT_ACTOR}|threads/{UUID}/settings|gateway/keys/{GW_KEY_ID})"
)
DELETE_DETAIL = re.compile(
    rf"/api/(?:threads/{UUID}/participants|gateway/keys/{GW_KEY_ID}|gateway/privacy/models/{PRIVACY_MODEL_ID})"
)


def settings(path):
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != {"listen", "port", "origin", "certfile", "keyfile"}:
        raise ValueError("配置需要 listen、port、origin、certfile、keyfile")
    if not all(isinstance(data[k], str) and data[k] for k in ("listen", "origin", "certfile", "keyfile")):
        raise ValueError("监听地址、HTTPS 源和证书路径须为非空字符串")
    ip = ipaddress.ip_address(data["listen"])
    if ip.is_unspecified or ip.is_multicast:
        raise ValueError("请指定本机一个具体的监听接口地址")
    if type(data["port"]) is not int or not 1 <= data["port"] <= 65535:
        raise ValueError("端口必须是 1 至 65535 的整数")
    raw = data["origin"]
    if not re.fullmatch(r"https://[A-Za-z0-9.\[\]:-]+", raw):
        raise ValueError("origin 只接受手机使用的 HTTPS 源，使用 ASCII 域名或 IP 和可选端口")
    origin = urlsplit(raw)
    host = origin.hostname
    if not host or origin.port == 0 or origin.netloc.endswith(":"):
        raise ValueError("origin 的域名或端口无效")
    if ":" in host:
        ipaddress.IPv6Address(host)
    elif not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", s) for s in host.split(".")):
        raise ValueError("origin 的域名无效")
    # Browsers omit the default port in Host and Origin.
    name = f"[{host}]" if ":" in host else host
    if origin.netloc.lower() != name + (f":{origin.port}" if origin.port is not None else ""):
        raise ValueError("origin 须使用完整有效的 HTTPS 域名及端口")
    authority = name
    if origin.port not in (None, 443):
        authority += f":{origin.port}"
    return ip, data["port"], authority, path.parent / data["certfile"], path.parent / data["keyfile"]


class MobileHandler(Handler):
    def reply(self, status, body, media="application/json; charset=utf-8", cookie=None, cache_control="no-store"):
        if cookie and "; Secure" not in cookie:
            cookie += "; Secure"
        super().reply(status, body, media, cookie, cache_control=cache_control)

    def _reject(self, status, body):
        """Send the denial before discarding any bytes still in flight (RFC 9112 §9.6)."""
        self.close_connection = True
        self.reply(status, body)
        # Closing a TLS socket with a queued POST body may reset it before the
        # peer receives the denial. Never parse the rejected body or wait for
        # ambiguous framing. Bound both total bytes and elapsed time.
        sizes = self.headers.get_all("Content-Length", [])
        if (self.headers.get_all("Transfer-Encoding") or self.headers.get_all("Expect")
                or len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,5}", sizes[0])):
            return
        left = int(sizes[0])
        if not 0 < left <= 16384 or not isinstance(getattr(self, "connection", None), ssl.SSLSocket):
            return
        self.wfile.flush()
        deadline = time.monotonic() + 0.2
        try:
            while left:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(8192, left))
                if not chunk:
                    break
                left -= len(chunk)
        except OSError:
            pass  # The response was sent. The connection is never reused.

    def dispatch(self, method):
        if self.headers.get_all("Host", []) != [self.server.authority]:
            return self._reject(421, {"error": "请从已配置的手机入口打开"})
        if self.headers.get_all("Authorization"):
            return self._reject(401, {"error": "手机入口只接受机主网页登录"})
        try:
            url = urlsplit(self.path)
        except ValueError:
            return self._reject(400, {"error": "请求地址无效"})
        if url.scheme or url.netloc or url.fragment:
            return self._reject(400, {"error": "请求地址无效"})
        path = url.path

        # 1. Public static / brand / Live2D assets first.
        if method == "GET" and (path in STATIC or path in BRAND_ASSETS or is_allowed_live2d_path(path)):
            return super().dispatch(method)

        # 2. Login / logout endpoints before session resolution.
        if method == "POST" and path in {"/api/login", "/api/logout"}:
            if self.headers.get_all("Origin", []) != ["https://" + self.server.authority]:
                return self._reject(403, {"error": "请在同一 HTTPS 工作区提交操作"})
            if self.headers.get_all("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                return self._reject(400, {"error": "请求长度无效"})
            if path == "/api/login" and not self.server.allow_login(self.client_address[0]):
                return self._reject(429, {"error": "登录尝试过多，请在一分钟后重试"})
            return super().dispatch(method)

        # 3. Overall mobile surface check (non-mobile routes remain 404).
        if method == "GET":
            allowed = path in READ or bool(READ_DETAIL.fullmatch(path))
        elif method == "POST":
            allowed = path in WRITE or bool(WRITE_DETAIL.fullmatch(path))
        elif method == "PUT":
            allowed = path in PUT_ROUTES
        elif method == "PATCH":
            allowed = bool(PATCH_DETAIL.fullmatch(path))
        elif method == "DELETE":
            allowed = bool(DELETE_DETAIL.fullmatch(path))
        else:
            allowed = False
        if not allowed:
            return self._reject(404, {"error": "手机工作区没有此入口"})

        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            if self.headers.get_all("Origin", []) != ["https://" + self.server.authority]:
                return self._reject(403, {"error": "请在同一 HTTPS 工作区提交操作"})
            cl_headers = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding") or (
                len(cl_headers) > 1 if method == "DELETE" else len(cl_headers) != 1
            ):
                return self._reject(400, {"error": "请求长度无效"})

        # 4. Resolve authenticated actor and enforce strict narrow allowlist for non-owner collaborators.
        actor = self.actor()
        if not actor:
            return self._reject(401, {"error": "请先登录协作台"})
        is_owner = actor == self.server.store.owner_id and not self.server.worker_only
        if not is_owner:
            if not self.server.store.is_collaborator(actor):
                return self._reject(403, {"error": "手机工作区仅面向机主与受邀协作者"})
            if method == "GET":
                collab_allowed = path in COLLAB_READ or bool(COLLAB_READ_DETAIL.fullmatch(path))
            elif method == "POST":
                collab_allowed = path in COLLAB_WRITE or bool(COLLAB_WRITE_DETAIL.fullmatch(path))
            elif method == "PATCH":
                collab_allowed = bool(COLLAB_PATCH_DETAIL.fullmatch(path))
            else:
                collab_allowed = False
            if not collab_allowed:
                return self._reject(403, {"error": "协作者仅可访问受邀圆桌入口"})

        super().dispatch(method)


class MobileRelay(Relay):
    allow_windows_setup = False

    def __init__(self, state, config):
        ip, port, self.authority, certificate, key = settings(config)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        # No interactive password prompt in a hosted service.
        def require_unlocked_key():
            raise ValueError("请配置本服务可读取的 TLS 私钥")
        context.load_cert_chain(certificate, key, password=require_unlocked_key)
        self.address_family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        self.login_attempts = deque()
        super().__init__((str(ip), port), state)
        try:
            if not self.store.owner_id:
                raise ValueError("此安装需要一个明确的机主身份")
            self.RequestHandlerClass = MobileHandler
            self.socket = context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
        except BaseException:
            self.server_close()
            raise

    def authenticate(self, token):
        actor = super().authenticate(token)
        if not actor:
            return None
        if actor == self.store.owner_id:
            return actor
        ident = self.identities.get(actor) or {}
        if ident.get("role") == "user" and not is_archived(ident) and self.store.is_collaborator(actor):
            try:
                self.store.check_access(actor)
            except Fault:
                return None
            return actor
        return None

    def allow_login(self, source):
        with self.lock:
            now = time.monotonic()
            while self.login_attempts and self.login_attempts[0][0] <= now - 60:
                self.login_attempts.popleft()
            if len(self.login_attempts) >= 64 or sum(ip == source for _, ip in self.login_attempts) >= 8:
                return False
            self.login_attempts.append((now, source))
            return True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--relay-port", type=int, help="本机 HTTP 中继端口，用于生成 MCP 启动命令")
    parser.add_argument("--mcp-http-port", type=int)
    parser.add_argument("--model-gateway-port", type=int)
    parser.add_argument("--model-gateway-host")
    args = parser.parse_args()
    if args.relay_port is not None and not 1 <= args.relay_port <= 65535:
        parser.error("本机 HTTP 中继端口须为 1 至 65535 的整数")
    try:
        with MobileRelay(args.state, args.config) as relay:
            relay.local_relay_port = args.relay_port
            if args.mcp_http_port is not None:
                relay.mcp_http_port = args.mcp_http_port
            relay.model_gateway_port = args.model_gateway_port
            relay.model_gateway_host = args.model_gateway_host
            print("手机工作区 HTTPS 入口已启动", flush=True)
            relay.serve_forever()
    except (ValueError, OSError) as error:
        parser.exit(2, f"手机入口启动失败：{error}\n")


if __name__ == "__main__":
    main()
