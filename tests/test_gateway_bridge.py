"""Tests for desk.gateway_bridge, /brand/* asset routes, and Mobile HTTPS gateway/brand allowlists."""
from contextlib import closing
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from desk.admin import init
from desk import gateway_bridge
from desk.mobile import MobileRelay, settings
from desk.server import BRAND_ASSETS, Relay, STATIC


class MockModelGatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _reply(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self):
        # Model gateway rejects browser Origin headers and validates Bearer key.
        if self.headers.get("Origin"):
            self._reply(401, {"error": "origin not allowed"})
            return False
        if self.headers.get("Authorization") != "Bearer " + self.server.expected_key:
            self._reply(401, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self):
        if not self._check_auth():
            return
        self.server.calls.append(("GET", self.path, None))
        if self.path == "/v1/gateway/status":
            self._reply(200, self.server.status_payload)
            return
        if self.path.startswith("/v1/gateway/usage"):
            self._reply(200, self.server.usage_payload)
            return
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        if not self._check_auth():
            return
        size = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(size).decode("utf-8")) if size else {}
        self.server.calls.append(("POST", self.path, body))
        if self.path == "/v1/gateway/unrest":
            self._reply(200, {"unrested": True, "request": body})
            return
        if self.path == "/v1/gateway/reload":
            self._reply(200, {"reloaded": True, "routes": ["smart-pool"]})
            return
        self._reply(404, {"error": "not found"})


class GatewayBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = init(Path(self.tmp.name) / ".relay", seed_demo=True)
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        self.owner_token = (self.state / "tokens/owner").read_text(encoding="utf-8").strip()
        self.agent_token = (self.state / "tokens/backend").read_text(encoding="utf-8").strip()

    def _http(self, method, path, body=None, token=None, headers=None):
        req_headers = dict(headers or {})
        if token is not None:
            req_headers["Authorization"] = "Bearer " + token
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        with closing(HTTPConnection("127.0.0.1", self.relay.server_port, timeout=5)) as conn:
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            return resp.status, resp.getheader("Content-Type", ""), resp.read()

    def _start_mock_gateway(self, key):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockModelGatewayHandler)
        server.expected_key = key
        server.calls = []
        # Include synthetic secret fields to prove gateway_bridge strips/redacts them.
        fake_provider_secret = "sk-" + "synthetic" * 4
        server.status_payload = {
            "service": "avalon-model-gateway",
            "routes": {
                "smart-pool": {
                    "strategy": "order",
                    "stays": "auto",
                    "cooldown_seconds": 60,
                    "retry_statuses": [429, 502, 503],
                    "upstreams": [
                        {
                            "index": 0,
                            "name": "primary",
                            "model": "gpt-5",
                            "protocols": ["chat", "responses"],
                            "healthy": True,
                            "cooldown_remaining_s": 0.0,
                            "api_key": fake_provider_secret,
                        }
                    ],
                }
            },
            "failovers": 2,
            "plugins": [
                {"type": "privacy_guard", "mode": "mask", "hits": 3, "note": f"leaked {key}"},
            ],
            "masking": {"mode": "mask", "hits": 3},
            "usage_summary": {
                "total_requests": 12,
                "prompt_tokens": 1200,
                "completion_tokens": 450,
                "cached_tokens": 300,
                "estimated_cost_usd": 0.042,
                "avg_ttft_ms": 210.5,
                "avg_tps": 48.2,
            },
        }
        server.usage_payload = {
            "summary": server.status_payload["usage_summary"],
            "by_alias": {"smart-pool": {"requests": 12}},
            "recent": [
                {
                    "alias": "smart-pool",
                    "protocol": "chat",
                    "upstream_name": "primary",
                    "status": 200,
                    "prompt_tokens": 100,
                    "completion_tokens": 40,
                    "token": "should-be-stripped",
                    "note": fake_provider_secret,
                }
            ],
        }
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, fake_provider_secret

    def test_me_features_and_owner_only_gateway_access(self):
        st, _, raw = self._http("GET", "/api/me", token=self.owner_token)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["features"]["gateway"])

        st, _, raw = self._http("GET", "/api/me", token=self.agent_token)
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(raw)["features"]["gateway"])

        for method, path, body in [
            ("GET", "/api/gateway/status", None),
            ("GET", "/api/gateway/usage", None),
            ("GET", "/api/gateway/snippets", None),
            ("POST", "/api/gateway/unrest", {"all": True}),
            ("POST", "/api/gateway/reload", {}),
        ]:
            self.assertEqual(self._http(method, path, body=body)[0], 401)
            self.assertEqual(self._http(method, path, body=body, token=self.agent_token)[0], 403)

    def test_offline_fallback_exact_structure(self):
        with patch.dict("os.environ", {}, clear=True):
            for endpoint in ("/api/gateway/status", "/api/gateway/usage"):
                st, _, raw = self._http("GET", endpoint, token=self.owner_token)
                self.assertEqual(st, 200)
                data = json.loads(raw)
                self.assertEqual(data, {
                    "configured": False,
                    "running": False,
                    "managed_running": False,
                    "host": "127.0.0.1",
                    "port": 8771,
                    "endpoints": {
                        "openai": "http://127.0.0.1:8771/v1",
                        "anthropic": "http://127.0.0.1:8771",
                        "gemini": "http://127.0.0.1:8771/v1beta",
                    },
                    "routes": {},
                    "failovers": 0,
                    "plugins": [],
                    "masking": {"mode": "off", "hits": 0},
                    "usage_summary": {
                        "total_requests": 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "cached_tokens": 0,
                        "estimated_cost_usd": 0.0,
                        "avg_ttft_ms": 0.0,
                        "avg_tps": 0.0,
                    },
                    "recent": [],
                })
            self.assertEqual(self._http("POST", "/api/gateway/unrest", {"all": True}, token=self.owner_token)[0], 503)
            self.assertEqual(self._http("POST", "/api/gateway/reload", {}, token=self.owner_token)[0], 503)

    def test_live_bridge_via_gateway_env_and_secret_scrubbing(self):
        gw_key = "test-model-gateway-key-0123456789abcdef"
        gw, fake_provider_secret = self._start_mock_gateway(gw_key)
        profiles_dir = self.state / "model-profiles"
        profiles_dir.mkdir(parents=True, exist_ok=True)
        (profiles_dir / "gateway.env").write_text(
            f"# Local test gateway env\nexport RELAYDESK_MODEL_KEY='{gw_key}'\nRELAYDESK_MODEL_PORT={gw.server_port}\n",
            encoding="utf-8",
        )
        with patch.dict("os.environ", {}, clear=True):
            st, _, raw = self._http("GET", "/api/gateway/status", token=self.owner_token)
            self.assertEqual(st, 200)
            body_text = raw.decode("utf-8")
            self.assertNotIn(gw_key, body_text)
            self.assertNotIn(fake_provider_secret, body_text)
            data = json.loads(body_text)
            self.assertTrue(data["configured"])
            self.assertTrue(data["running"])
            self.assertEqual(data["port"], gw.server_port)
            self.assertEqual(data["failovers"], 2)
            self.assertEqual(data["masking"], {"mode": "mask", "hits": 3})
            self.assertEqual(data["usage_summary"]["total_requests"], 12)
            self.assertNotIn("api_key", data["routes"]["smart-pool"]["upstreams"][0])

            st, _, raw = self._http("GET", "/api/gateway/usage?limit=10", token=self.owner_token)
            self.assertEqual(st, 200)
            usage_text = raw.decode("utf-8")
            self.assertNotIn(gw_key, usage_text)
            self.assertNotIn(fake_provider_secret, usage_text)
            usage = json.loads(usage_text)
            self.assertTrue(usage["running"])
            self.assertEqual(usage["usage_summary"]["cached_tokens"], 300)
            self.assertEqual(len(usage["recent"]), 1)
            self.assertNotIn("token", usage["recent"][0])

            st, _, raw = self._http("POST", "/api/gateway/unrest",
                                    {"alias": "smart-pool", "upstream_index": 0}, token=self.owner_token)
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(raw)["unrested"])

            st, _, _ = self._http("POST", "/api/gateway/unrest", {"bad": 1}, token=self.owner_token)
            self.assertEqual(st, 400)

            st, _, raw = self._http("POST", "/api/gateway/reload", {}, token=self.owner_token)
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(raw)["reloaded"])

        # After gateway shuts down, status/usage return HTTP 200 with configured=True, running=False.
        gw.shutdown()
        gw.server_close()
        with patch.dict("os.environ", {}, clear=True):
            st, _, raw = self._http("GET", "/api/gateway/status", token=self.owner_token)
            self.assertEqual(st, 200)
            offline = json.loads(raw)
            self.assertTrue(offline["configured"])
            self.assertFalse(offline["running"])

    def test_snippets_zero_secrets_and_custom_params(self):
        st, _, raw = self._http("GET", "/api/gateway/snippets?model=relay-codex&port=8772&mcp_port=8776",
                                token=self.owner_token)
        self.assertEqual(st, 200)
        text = raw.decode("utf-8")
        self.assertNotIn(self.owner_token, text)
        self.assertNotIn("/home/", text)
        data = json.loads(text)
        self.assertEqual(data["port"], 8772)
        self.assertEqual(data["mcp_port"], 8776)
        self.assertEqual(data["model"], "relay-codex")
        for client in ("codex", "claude", "hermes", "openai"):
            self.assertIn(client, data["clients"])
            self.assertIn("8772", data[client])
        self.assertIn("models", data["pool_template"])
        self.assertIn("codex mcp add", data["mcp"]["codex"])
        self.assertIn("http://127.0.0.1:8776/mcp", data["mcp"]["codex"])
        agy_mcp = json.loads(data["mcp"]["antigravity"])
        self.assertEqual(agy_mcp["mcpServers"]["avalon-antigravity"]["url"], "http://127.0.0.1:8776/mcp")
        self.assertEqual(self._http("GET", "/api/gateway/snippets?port=99999", token=self.owner_token)[0], 400)

    def test_static_entries_and_brand_assets_including_missing_webp_404(self):
        self.assertEqual(STATIC["/gateway.js"], "gateway.js")
        self.assertEqual(STATIC["/saber.js"], "saber.js")

        st, ctype, raw = self._http("GET", "/brand/avalon-star.svg")
        self.assertEqual(st, 200)
        self.assertEqual(ctype, "image/svg+xml")
        self.assertIn(b"<svg", raw)

        st, ctype, raw = self._http("GET", "/brand/asset-manifest.json")
        self.assertEqual(st, 200)
        self.assertEqual(ctype, "application/json; charset=utf-8")
        self.assertEqual(json.loads(raw)["brand"], "Avalon")

        # The source edition has neutral images. An empty full edition remains 404.
        empty_brand = Path(self.tmp.name) / "empty-brand"
        empty_brand.mkdir()
        for route in BRAND_ASSETS:
            if route.endswith(".webp"):
                st, ctype, content = self._http("GET", route)
                self.assertEqual(st, 200)
                self.assertEqual(ctype, "image/svg+xml")
                self.assertTrue(content.startswith(b"<svg"))
                with patch("desk.server.BRAND_ROOT", empty_brand):
                    st_missing, _, _ = self._http("GET", route)
                    self.assertEqual(st_missing, 404)

        # Path traversal and non-allowlisted names must return 404.
        for bad in ("/brand/unknown.webp", "/brand/../app.js", "/brand/%2e%2e/app.js"):
            self.assertEqual(self._http("GET", bad)[0], 404)

    def test_mobile_https_allowlist_for_gateway_and_brand(self):
        import shutil
        folder = Path(self.tmp.name) / "mobile"
        folder.mkdir()
        openssl_bin = shutil.which("openssl")
        if openssl_bin:
            subprocess.run(
                [openssl_bin, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                 "-keyout", str(folder / "m.key"), "-out", str(folder / "m.pem")],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=20,
            )
        else:
            from datetime import datetime, timedelta, timezone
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
                .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
                .sign(priv, hashes.SHA256())
            )
            (folder / "m.key").write_bytes(
                priv.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.TraditionalOpenSSL,
                    serialization.NoEncryption(),
                )
            )
            (folder / "m.pem").write_bytes(cert_obj.public_bytes(serialization.Encoding.PEM))
        cfg = folder / "mobile.json"
        cfg.write_text(json.dumps({
            "listen": "127.0.0.1", "port": 8443, "origin": "https://localhost",
            "certfile": "m.pem", "keyfile": "m.key",
        }), encoding="utf-8")
        ip, _, host, cert, key = settings(cfg)
        with patch("desk.mobile.settings", return_value=(ip, 0, host, cert, key)):
            mobile = MobileRelay(self.state, cfg)
        self.addCleanup(mobile.server_close)
        thread = threading.Thread(target=mobile.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(mobile.shutdown)
        tls = ssl.create_default_context(cafile=str(cert))

        def req(method, path, data=None, cookie=None, **extras):
            headers = {"Host": "localhost", **extras}
            if cookie:
                headers["Cookie"] = cookie
            body = None
            if data is not None:
                body = json.dumps(data).encode("utf-8")
                headers["Content-Type"] = "application/json"
                headers.setdefault("Origin", "https://localhost")
            with closing(HTTPSConnection("localhost", mobile.server_port, context=tls, timeout=5)) as conn:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                return resp.status, resp.getheader("Content-Type", ""), resp.read(), resp.getheader("Set-Cookie", "")

        # Brand assets work before login with valid Host; unknown brand path is 404.
        st, ctype, _, _ = req("GET", "/brand/avalon-star.svg")
        self.assertEqual((st, ctype), (200, "image/svg+xml"))
        self.assertEqual(req("GET", "/brand/not-allowlisted.svg")[0], 404)
        self.assertEqual(req("GET", "/brand/avalon-star.svg", Host="wrong.example")[0], 421)

        # Login with owner token via cookie; Bearer Authorization stays rejected on mobile.
        self.assertEqual(req("GET", "/api/gateway/status", Authorization="Bearer " + self.owner_token)[0], 401)
        st, _, _, set_cookie = req("POST", "/api/login", {"token": self.owner_token})
        self.assertEqual(st, 200)
        self.assertIn("; Secure", set_cookie)
        cookie = set_cookie.split(";")[0]

        with patch.dict("os.environ", {}, clear=True):
            st, _, raw, _ = req("GET", "/api/gateway/status", cookie=cookie)
            self.assertEqual(st, 200)
            self.assertFalse(json.loads(raw)["running"])
            self.assertEqual(req("GET", "/api/gateway/usage", cookie=cookie)[0], 200)
            self.assertEqual(req("GET", "/api/gateway/snippets", cookie=cookie)[0], 200)
            # POST endpoints require matching HTTPS Origin and pass allowlist (503 when gateway offline).
            self.assertEqual(req("POST", "/api/gateway/unrest", {"all": True}, cookie=cookie,
                                 Origin="https://evil.example")[0], 403)
            self.assertEqual(req("POST", "/api/gateway/unrest", {"all": True}, cookie=cookie)[0], 503)
            self.assertEqual(req("POST", "/api/gateway/reload", {}, cookie=cookie)[0], 503)
            # Wrong method or unlisted gateway path is 404.
            self.assertEqual(req("POST", "/api/gateway/status", {}, cookie=cookie)[0], 404)
            self.assertEqual(req("GET", "/api/gateway/unknown", cookie=cookie)[0], 404)


if __name__ == "__main__":
    unittest.main()
