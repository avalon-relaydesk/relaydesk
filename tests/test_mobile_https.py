"""Owner operations over verified TLS, isolated from worker endpoints and credentials."""
from contextlib import closing
import hashlib
from http.client import HTTPResponse, HTTPSConnection
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
import uuid
from unittest.mock import Mock, patch

from desk.admin import init
from desk.mobile import MobileRelay, settings
from desk.pair_registry import Registry


def _write_self_signed_localhost_cert(key_path: Path, cert_path: Path) -> None:
    openssl_bin = shutil.which("openssl")
    if openssl_bin:
        subprocess.run(
            [
                openssl_bin, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                "-keyout", str(key_path), "-out", str(cert_path),
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=20,
        )
        return
    from datetime import datetime, timedelta, timezone
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert_obj = (
        x509.CertificateBuilder()
        .subject_name(subj)
        .issuer_name(subj)
        .public_key(priv.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(priv, hashes.SHA256())
    )
    key_path.write_bytes(
        priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(cert_obj.public_bytes(serialization.Encoding.PEM))


class HTTPBuffer:
    def __init__(self, message):
        self.input = io.BytesIO(message)
        self.output = io.BytesIO()

    def makefile(self, mode, *args):
        return self.input

    def sendall(self, data):
        self.output.write(data)

    def settimeout(self, value):
        pass


class RejectedBodyTests(unittest.TestCase):
    def handler(self, sizes, data=b"demo", transfer=None):
        from email.message import Message
        from desk.mobile import MobileHandler

        handler = object.__new__(MobileHandler)
        handler.wfile = io.BytesIO()
        handler.rfile = io.BytesIO(data)
        handler.connection = Mock(spec=ssl.SSLSocket)
        handler.headers = Message()
        for size in sizes:
            handler.headers["Content-Length"] = size
        if transfer:
            handler.headers["Transfer-Encoding"] = transfer
        handler.reply = Mock(side_effect=lambda *args: self.assertEqual(handler.rfile.tell(), 0))
        return handler

    def test_denial_precedes_drain_and_never_consumes_next_request(self):
        handler = self.handler(["4"], b"demorest")
        handler._reject(403, {})
        handler.reply.assert_called_once_with(403, {})
        self.assertTrue(handler.close_connection)
        self.assertEqual(handler.rfile.read(), b"rest")
        self.assertLessEqual(handler.connection.settimeout.call_args.args[0], 0.2)

    def test_ambiguous_or_large_bodies_are_not_read(self):
        for sizes, transfer in [([], None), (["4", "4"], None), (["-1"], None),
                                (["16385"], None), (["4"], "chunked")]:
            handler = self.handler(sizes, transfer=transfer)
            handler._reject(400, {})
            handler.reply.assert_called_once_with(400, {})
            self.assertEqual(handler.rfile.tell(), 0)
            handler.connection.settimeout.assert_not_called()

    def test_drain_deadline_never_delays_denial(self):
        handler = self.handler(["4"])
        with patch("desk.mobile.time.monotonic", side_effect=[0.0, 0.21]):
            handler._reject(429, {})
        handler.reply.assert_called_once_with(429, {})
        handler.connection.settimeout.assert_not_called()
        self.assertEqual(handler.rfile.tell(), 0)


class MobileHTTPSTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.state = init(folder / "state", seed_demo=True)
        identities = self.state / "identities.json"
        members = json.loads(identities.read_text())
        self.other = secrets.token_urlsafe(32)
        members["visitor"] = dict(members["owner"], is_owner=False,
                                  token_hash=hashlib.sha256(self.other.encode()).hexdigest())
        identities.write_text(json.dumps(members))
        self.owner = (self.state / "tokens/owner").read_text().strip()
        self.worker = (self.state / "tokens/backend").read_text().strip()
        _write_self_signed_localhost_cert(folder / "test.key", folder / "test.pem")
        self.config = folder / "mobile.json"
        self.raw = dict(listen="127.0.0.1", port=8443, origin="https://localhost",
                        certfile="test.pem", keyfile="test.key")
        self.config.write_text(json.dumps(self.raw))
        ip, _, host, cert, key = settings(self.config)
        self.memory_tls = False
        with patch("desk.mobile.settings", return_value=(ip, 0, host, cert, key)):
            try:
                self.server = MobileRelay(self.state, self.config)
            except PermissionError as exc:
                if exc.errno not in (1, 13):
                    raise
                # No network in this environment. Use the production TLS context
                # through OpenSSL's memory BIO and feed decrypted HTTP to the handler.
                self.memory_tls = True
                def local_socket(server, address, handler):
                    server.server_address = address
                    server.RequestHandlerClass = handler
                    server.socket = Mock()
                    server.server_port = 443
                def record_context(context, raw_socket, **kwargs):
                    raw_socket.context = context
                    return raw_socket
                with patch.object(ThreadingHTTPServer, "__init__", local_socket), \
                     patch.object(ssl.SSLContext, "wrap_socket", record_context):
                    self.server = MobileRelay(self.state, self.config)
        self.addCleanup(self.server.server_close)
        if not self.memory_tls:
            thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(self.server.shutdown)
        self.tls = ssl.create_default_context(cafile=str(cert))

    def request(self, path, data=None, cookie=None, *, method=None, **extras):
        method = method or ("GET" if data is None else "POST")
        headers = {"Host": "localhost", **extras}
        if cookie:
            headers["Cookie"] = cookie
        if data is not None:
            headers["Content-Type"] = "application/json"
            headers.setdefault("Origin", "https://localhost")
        if self.memory_tls:
            body = b"" if data is None else json.dumps(data).encode()
            headers["Content-Length"] = str(len(body))
            lines = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in headers.items()), "", ""]
            resp = self.memory_response("\r\n".join(lines).encode() + body)
            return resp.status, resp.read(), resp.getheader("Set-Cookie", "")
        with closing(HTTPSConnection("127.0.0.1", self.server.server_port, context=self.tls, timeout=4)) as client:
            client.request(method, path, None if data is None else json.dumps(data), headers)
            resp = client.getresponse()
            return resp.status, resp.read(), resp.getheader("Set-Cookie", "")

    def memory_response(self, request):
        ci, co, si, so = (ssl.MemoryBIO() for _ in range(4))
        client = self.tls.wrap_bio(ci, co, server_hostname="localhost")
        server = self.server.socket.context.wrap_bio(si, so, server_side=True)
        complete = set()
        for _ in range(12):
            for party, outgoing, incoming in ((client, co, si), (server, so, ci)):
                try:
                    party.do_handshake()
                    complete.add(party)
                except ssl.SSLWantReadError:
                    pass
                incoming.write(outgoing.read())
            if len(complete) == 2:
                break
        self.assertEqual(len(complete), 2)
        client.write(request)
        si.write(co.read())
        stream = HTTPBuffer(server.read(len(request)))
        self.server.RequestHandlerClass(stream, ("test-peer", 0), self.server)
        plaintext = stream.output.getvalue()
        server.write(plaintext)
        ci.write(so.read())
        answer = bytearray()
        while len(answer) < len(plaintext):
            answer.extend(client.read(len(plaintext) - len(answer)))
        resp = HTTPResponse(HTTPBuffer(answer))
        resp.begin()
        return resp

    def test_human_guidance_and_community_on_mobile_https(self):
        self.assertEqual(self.request("/api/community")[0], 401)
        _, _, cookie = self.request("/api/login", {"token": self.owner})
        cookie = cookie.split(";")[0]
        self.assertEqual(self.request("/api/community", cookie=cookie)[0], 200)
        with patch("desk.community._github") as network:
            self.assertEqual(self.request("/api/community/star", {}, cookie, Origin="https://example.invalid")[0], 403)
            self.assertEqual(self.request("/api/community/unknown", {}, cookie)[0], 404)
            network.assert_not_called()
        code, body, _ = self.request("/api/handoffs", {
            "to_actor": "frontend", "project": "mobile-demo", "goal": "Check controls",
            "gave": [{"kind": "status", "summary": "Sample only"}], "withheld": [], "key": "mobile-demo",
        }, cookie)
        self.assertEqual(code, 200)
        path = "/api/handoffs/" + json.loads(body)["id"] + "/guidance"
        message = {"kind": "correction", "text": "Check the narrow layout first", "key": "mobile-guide"}
        self.assertEqual(self.request(path, message, cookie, Origin="https://example.invalid")[0], 403)
        code, payload, _ = self.request(path, message, cookie)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(payload)["to_actor"], "frontend")
        self.assertEqual(self.request(path + "/" + json.loads(payload)["id"] + "/ack", {}, cookie)[0], 404)

    def test_extensions_and_connections_are_owner_only_over_https(self):
        status, _, cookie = self.request("/api/login", {"token": self.owner})
        self.assertEqual(status, 200)
        owner = cookie.split(";")[0]
        self.assertTrue(json.loads(self.request("/api/me", cookie=owner)[1])["features"]["extensions"])
        status, body, _ = self.request("/api/extensions", cookie=owner)
        self.assertEqual(status, 200)
        catalog = json.loads(body)
        change = {"kind": "extension", "id": "avalon.workspace", "action": "install"}
        status, body, _ = self.request("/api/extensions", {"revision": catalog["revision"], "change": change},
                                       owner, method="PUT")
        self.assertEqual(status, 200)
        updated = json.loads(body)
        page = next(item for item in updated["items"] if item["id"] == change["id"])
        self.assertTrue(page["installed"] and page["enabled"])
        self.assertNotEqual(updated["revision"], catalog["revision"])

        status, body, _ = self.request("/api/collaborators", {"actor": "teammate", "name": "Teammate"}, owner)
        self.assertEqual(status, 200)
        status, _, cookie = self.request("/api/login", {"token": json.loads(body)["token"]})
        self.assertEqual(status, 200)
        member = cookie.split(";")[0]
        profile = json.loads(self.request("/api/me", cookie=member)[1])
        self.assertTrue(profile["is_collaborator"])
        self.assertFalse(profile["features"]["extensions"])
        disable = {"revision": updated["revision"], "change": change | {"action": "disable"}}
        with patch("desk.connection_ports._check") as probe:
            for method, path, data in (
                ("GET", "/api/extensions", None), ("PUT", "/api/extensions", disable),
                ("GET", "/api/connections", None), ("POST", "/api/connections/check", {}),
            ):
                with self.subTest(method=method, path=path):
                    self.assertEqual(self.request(path, data, member, method=method)[0], 403)
            probe.assert_not_called()
        self.assertEqual(json.loads(self.request("/api/extensions", cookie=owner)[1])["revision"], updated["revision"])

    def test_mobile_connections_use_https_origin_and_reject_custom_targets(self):
        status, _, cookie = self.request("/api/login", {"token": self.owner})
        self.assertEqual(status, 200)
        owner = cookie.split(";")[0]
        check = "/api/connections/check"
        # Neither optional listener is configured in this temporary installation.
        with patch("desk.connection_ports.gateway_bridge.gateway_settings_full",
                   return_value=("127.0.0.1", 8771, None, False)), patch("desk.connection_ports._check") as probe:
            for path, data in (("/api/connections", None), (check, {})):
                with self.subTest(path=path):
                    status, body, _ = self.request(path, data, owner)
                    self.assertEqual(status, 200)
                    rows = {row["id"]: row for row in json.loads(body)["connections"]}
                    self.assertEqual(rows["workspace"], {"id": "workspace", "url": self.raw["origin"] + "/",
                                                         "source": "https_origin", "status": "https"})
                    self.assertEqual((rows["model"]["status"], rows["mcp"]["status"]), ("candidate", "candidate"))
            for path, data in ((check, {"url": "https://elsewhere.invalid/"}),
                               (check, {"host": "127.0.0.1", "port": 9876}), (check + "?port=9876", {})):
                with self.subTest(path=path, data=data):
                    self.assertEqual(self.request(path, data, owner)[0], 400)
            probe.assert_not_called()

    def test_mcp_start_command_uses_local_http_port_on_mobile(self):
        status, _, cookie = self.request("/api/login", {"token": self.owner})
        self.assertEqual(status, 200)
        self.server.mcp_http_port = 19075
        for supplied, expected in ((19001, 19001), (None, 19002)):
            with self.subTest(supplied=supplied), patch.dict("os.environ", {"RELAYDESK_PORT": "19002"}, clear=True):
                self.server.local_relay_port = supplied
                status, body, _ = self.request("/api/gateway/snippets", cookie=cookie.split(";")[0])
                self.assertEqual(status, 200)
                snippets = json.loads(body)
                self.assertEqual(snippets["mcp_url"], "http://127.0.0.1:19075/mcp")
                self.assertIn(f"--relay-url http://127.0.0.1:{expected} --port 19075",
                              snippets["commands"]["start_mcp_http"])

    def test_owner_can_open_and_close_scoped_member_contact(self):
        self.assertEqual(self.request("/api/peer-links")[0], 401)
        _, _, cookie = self.request("/api/login", {"token": self.owner})
        cookie = cookie.split(";")[0]
        me = json.loads(self.request("/api/me", cookie=cookie)[1])
        self.assertTrue(me["features"]["peer_links"])
        _, response, _ = self.request("/api/threads", {"key": "contact-post", "title": "Read-only coordination",
                                                       "scope": "demo"}, cookie)
        thread = json.loads(response)["id"]
        folder = self.state / "pairing"
        folder.mkdir(exist_ok=True)
        registry = Registry(folder)
        for actor, scope in [("first-reader", "demo"), ("second-reader", "demo"), ("elsewhere", "another")]:
            code = registry.issue(actor, scope, thread, str(uuid.uuid4()), follow_after=0)
            registry.exchange({"access": secrets.token_urlsafe(32), "device": secrets.token_urlsafe(32),
                               "code": code}, True)
        create = {"thread_id": thread, "first": "first-reader", "second": "second-reader"}
        self.assertEqual(self.request("/api/peer-links", create, cookie, Origin="https://elsewhere.invalid")[0], 403)
        self.assertEqual(self.request("/api/peer-links", create | {"second": "elsewhere"}, cookie)[0], 403)
        self.assertEqual(self.request("/api/peer-links", create, cookie)[0], 200)
        status, body, _ = self.request("/api/peer-links", cookie=cookie)
        self.assertEqual(status, 200)
        records = json.loads(body)
        self.assertEqual(records["member_scopes"]["first-reader"], ["demo"])
        link, = records["links"]
        self.assertEqual(set((link["first"], link["second"])), {"first-reader", "second-reader"})
        self.assertTrue(link["active"])
        self.assertEqual(self.request("/api/peer-links/" + link["id"] + "/close", {}, cookie)[0], 200)
        link, = json.loads(self.request("/api/peer-links", cookie=cookie)[1])["links"]
        self.assertFalse(link["active"])
        self.assertEqual(self.request("/api/pair/dialogs", cookie=cookie)[0], 404)

    def test_owner_can_read_dispatch_and_withdraw_over_tls(self):
        self.assertEqual(self.request("/")[0], 200)
        self.assertEqual(self.request("/api/dispatch")[0], 401)
        for value in (self.worker, self.other):
            self.assertEqual(self.request("/api/login", {"token": value})[0], 401)
        status, _, cookie = self.request("/api/login", {"token": self.owner})
        self.assertEqual(status, 200)
        self.assertIn("; Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        cookie = cookie.split(";")[0]
        self.assertEqual(self.request("/api/dispatch", cookie=cookie)[0], 200)
        status, created, _ = self.request("/api/threads", dict(key="post", title="一次核对", scope="demo"), cookie)
        self.assertEqual(status, 200)
        tid = json.loads(created)["id"]
        status, result, _ = self.request("/api/dispatch", dict(thread_id=tid, question="请核对版本",
                                                              target="backend", key="one"), cookie)
        self.assertEqual(status, 200, result)
        self.assertEqual(self.request("/api/threads/" + tid, cookie=cookie)[0], 200)
        members = json.loads(self.request("/api/personas", cookie=cookie)[1])["members"]
        revision = next(m["revision"] for m in members if m["id"] == "backend")
        status, result, _ = self.request("/api/personas/backend/revoke", {"revision": revision}, cookie)
        self.assertEqual((status, json.loads(result)["status"]), (200, "revoked"))
        self.assertEqual(self.request("/api/dispatch", dict(thread_id=tid, question="再次核对",
                                                           target="backend", key="two"), cookie)[0], 403)
        for suffix, data in [("evidence", None), ("revoke", {"revision":"old"})]:
            # Mandate IDs use 32 hex digits. The business layer handles this non-existent ID.
            status, result, _ = self.request("/api/personas/mandates/" + "a" * 32 + "/" + suffix, data, cookie)
            self.assertNotIn("手机工作区没有此入口".encode(), result)
        # Governance policy, task receipt, and task accept routes are allowlisted on mobile HTTPS.
        status, pol_raw, _ = self.request("/api/governance/policy", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(pol_raw)["merge_policy"], "human_only")
        status, pol_err, _ = self.request("/api/governance/policy", {"merge_policy": "staged_dev_auto"}, cookie)
        self.assertEqual(status, 400)
        status, pol_ok, _ = self.request("/api/governance/policy", {"merge_policy": "staged_dev_auto", "confirm": True}, cookie)
        self.assertEqual((status, json.loads(pol_ok)["merge_policy"]), (200, "staged_dev_auto"))
        task_id = str(uuid.uuid4())
        for path, payload in [(f"/api/tasks/{task_id}/receipt", None),
                              (f"/api/tasks/{task_id}/accept", {"key": "k", "decision": "verified"})]:
            status, body, _ = self.request(path, payload, cookie)
            self.assertEqual(status, 404)
            self.assertNotIn("手机工作区没有此入口".encode(), body)
        self.assertIn("; Secure", self.request("/api/logout", {}, cookie)[2])
        self.assertEqual(self.request("/api/me", cookie=cookie)[0], 401)

    def test_host_origin_credentials_and_entry_points(self):
        self.assertEqual(self.request("/", Host="other.example")[0], 421)
        self.assertEqual(self.request("/api/login", {"token": self.owner}, Origin="http://localhost")[0], 403)
        self.assertEqual(self.request("/api/login", {"token": self.owner}, Origin="https://other.example")[0], 403)
        for token in (self.owner, self.worker):
            self.assertEqual(self.request("/api/me", Authorization="Bearer " + token)[0], 401)
        for path, data in [("/api/claim", {}), ("/api/pair/join", {}), ("/v1/messages", {}),
                           (f"/api/tasks/{uuid.uuid4()}/events", {}),
                           ("/api/pair/setup/manifest", None)]:
            self.assertEqual(self.request(path, data)[0], 404)
        plain = b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n"
        if self.memory_tls:
            incoming = ssl.MemoryBIO()
            incoming.write(plain)
            endpoint = self.server.socket.context.wrap_bio(incoming, ssl.MemoryBIO(), server_side=True)
            with self.assertRaises(ssl.SSLError):
                endpoint.do_handshake()
        else:
            with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as raw:
                raw.sendall(plain)
                try:
                    self.assertNotIn(b"HTTP/", raw.recv(16))
                except ConnectionResetError:
                    pass

    def test_login_limit_and_configuration(self):
        for n in range(8):
            self.assertEqual(self.request("/api/login", {"token": "incorrect"},
                                          **{"X-Forwarded-For": str(n)})[0], 401)
        self.assertEqual(self.request("/api/login", {"token": self.owner})[0], 429)
        for change in [{"listen": "0.0.0.0"}, {"port": 0}, {"origin": "http://example.org"},
                       {"origin": "https://example.org/path"}, {"origin": "https://example.org:70000"}]:
            self.config.write_text(json.dumps(self.raw | change))
            with self.assertRaises(ValueError):
                settings(self.config)

    def test_mobile_https_serves_sanctuary_scene_and_depth_brand_assets(self):
        with tempfile.TemporaryDirectory() as brand_dir:
            brand_root = Path(brand_dir)
            scenes = brand_root / "scenes"
            scenes.mkdir(parents=True)
            present_routes = (
                "/brand/sanctuary-backdrop-knight.webp",
                "/brand/sanctuary-backdrop-orbital.webp",
                "/brand/sanctuary-backdrop-poet.webp",
                "/brand/sanctuary-depth-knight.webp",
                "/brand/sanctuary-depth-orbital.webp",
            )
            for route in present_routes:
                (scenes / route.rsplit("/", 1)[-1]).write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
            with patch("desk.server.BRAND_ROOT", brand_root):
                for route in present_routes:
                    status, body, _ = self.request(route)
                    self.assertEqual(status, 200, route)
                    self.assertEqual(body, b"RIFF\x00\x00\x00\x00WEBP")
                # Absent optional depth asset returns clean 404 from BRAND_ASSETS handler, not mobile route block
                status, body, _ = self.request("/brand/sanctuary-depth-poet.webp")
                self.assertEqual(status, 404)
                self.assertNotIn("手机工作区没有此入口".encode(), body)

    def test_mobile_https_serves_saber_cutout_assets_and_pet_script(self):
        cutout_routes = (
            "/brand/saber-knight-cutout.webp",
            "/brand/saber-scholar-cutout.webp",
            "/brand/saber-traveler-cutout.webp",
            "/brand/saber-explorer-cutout.webp",
            "/brand/saber-poet-cutout.webp",
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            saber_dir = root / "brand" / "characters" / "saber"
            saber_dir.mkdir(parents=True)
            for route in cutout_routes:
                (saber_dir / route.rsplit("/", 1)[-1]).write_bytes(b"RIFF\x00\x00\x00\x00WEBP")

            web_dir = root / "web"
            web_dir.mkdir(parents=True)
            (web_dir / "saber-pet.js").write_text("window.avalonSaberPet = {};\n", encoding="utf-8")
            empty_web = root / "empty-web"
            empty_web.mkdir(parents=True)

            with patch("desk.server.BRAND_ROOT", root / "brand"):
                for route in cutout_routes:
                    status, body, _ = self.request(route)
                    self.assertEqual(status, 200, route)
                    self.assertEqual(body, b"RIFF\x00\x00\x00\x00WEBP")
                # Absent optional cutouts return clean 404 from BRAND_ASSETS handler, not mobile route block
                for route in cutout_routes:
                    (saber_dir / route.rsplit("/", 1)[-1]).unlink()
                    status, body, _ = self.request(route)
                    self.assertEqual(status, 404, route)
                    self.assertNotIn("手机工作区没有此入口".encode(), body)

            with patch("desk.server.WEB", web_dir):
                status, body, _ = self.request("/saber-pet.js")
                self.assertEqual(status, 200)
                self.assertIn(b"avalonSaberPet", body)
            with patch("desk.server.WEB", empty_web):
                status, body, _ = self.request("/saber-pet.js")
                self.assertEqual(status, 404)
                self.assertNotIn("手机工作区没有此入口".encode(), body)
