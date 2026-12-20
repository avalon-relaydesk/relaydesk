"""Tests for desk.event_bus (SSE), /brand/live2d/*, /api/agents*, /api/edge/status, Mobile HTTPS, and service --mcp-http-port."""
from argparse import Namespace
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from desk.admin import init
from desk import event_bus
from desk.event_bus import EventBus
from desk.mobile import MobileRelay, settings
from desk.server import BRAND_ASSETS, Relay, STATIC, is_allowed_live2d_path, resolve_live2d_asset
from desk.service import components, render_unit


def _read_sse_event(resp):
    """Read one SSE event (or comment) from an HTTPResponse stream."""
    event_id = None
    event_type = None
    data_lines = []
    comments = []
    while True:
        raw_line = resp.fp.readline()
        if not raw_line:
            return None
        line = raw_line.decode("utf-8").rstrip("\r\n")
        if line == "":
            if event_type is not None or data_lines or comments:
                return {
                    "id": event_id,
                    "event": event_type,
                    "data": json.loads("\n".join(data_lines)) if data_lines else None,
                    "comments": comments,
                }
            continue
        if line.startswith(":"):
            comments.append(line[1:].strip())
        elif line.startswith("id:"):
            event_id = line[3:].strip()
        elif line.startswith("event:"):
            event_type = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
        elif line.startswith("retry:"):
            continue


class EventBusUnitTests(unittest.TestCase):
    def test_monotonic_ids_backpressure_replay_filtering_and_secret_scrubbing(self):
        bus = EventBus(max_queue_size=3, max_history=10, heartbeat_seconds=0.05)
        self.addCleanup(bus.close)

        ev1 = bus.publish("roundtable.turn", {"roundtable_id": "rt-1", "token": "never-leak", "note": "Bearer synthetic-secret-xyz"})
        ev2 = bus.publish("allowance.warning", {"id": "codex", "pct": 85})
        self.assertEqual((ev1["id"], ev2["id"]), (1, 2))
        self.assertNotIn("token", ev1["data"])
        self.assertNotIn("synthetic-secret-xyz", json.dumps(ev1["data"]))

        # Owner replays both events after id=0; non-owner member must NOT see owner-only allowance.*!
        with bus.subscribe(last_event_id=0, actor="owner", is_owner=True) as owner_sub, \
             bus.subscribe(last_event_id=0, actor="backend", is_owner=False) as member_sub:
            self.assertEqual(bus.subscriber_count(), 2)
            o1 = owner_sub.get(timeout=1.0)
            o2 = owner_sub.get(timeout=1.0)
            self.assertEqual((o1["event"], o2["event"]), ("roundtable.turn", "allowance.warning"))

            m1 = member_sub.get(timeout=1.0)
            m2 = member_sub.get(timeout=0.05)
            self.assertEqual(m1["event"], "roundtable.turn")
            self.assertIsNone(m2)

            # Bounded queue backpressure: overflow drops oldest without blocking publisher
            for idx in range(5):
                bus.publish("handoff.updated", {"n": idx})
            self.assertGreaterEqual(owner_sub.dropped, 2)
            drained = []
            while True:
                item = owner_sub.get(timeout=0.05)
                if item is None:
                    break
                drained.append(item["data"]["n"])
            self.assertEqual(drained, [2, 3, 4])

        # Context manager exit cleans up subscribers with zero leak.
        self.assertEqual(bus.subscriber_count(), 0)

    def test_heartbeat_comment_and_fast_close(self):
        bus = EventBus(heartbeat_seconds=0.04)
        frames = []

        def reader():
            with bus.subscribe(is_owner=True) as sub:
                for chunk in sub.iter_sse(heartbeat_seconds=0.04):
                    frames.append(chunk)
                    if len(frames) >= 2:
                        break

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertGreaterEqual(len(frames), 2)
        self.assertTrue(frames[0].startswith(b": keepalive "))
        self.assertEqual(bus.subscriber_count(), 0)
        bus.close()


class RealtimeSSEAndWiringTests(unittest.TestCase):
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

    def _http(self, method, path, body=None, token=None):
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", self.relay.server_port, timeout=5)) as conn:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.getheader("Content-Type", ""), resp.read()

    def test_sse_stream_hello_live_events_and_clean_shutdown(self):
        # Unauthenticated rejected; POST rejected
        self.assertEqual(self._http("GET", "/api/events/stream")[0], 401)
        self.assertEqual(self._http("POST", "/api/events/stream", {}, token=self.owner_token)[0], 405)

        conn = HTTPConnection("127.0.0.1", self.relay.server_port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/events/stream", headers={"Authorization": "Bearer " + self.owner_token})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "text/event-stream")
        self.assertEqual(resp.getheader("Cache-Control"), "no-cache")

        hello = _read_sse_event(resp)
        self.assertIsNotNone(hello)
        self.assertIsNone(hello["id"])
        self.assertEqual(hello["event"], "hello")
        self.assertEqual(hello["data"]["actor"], "owner")
        self.assertTrue(hello["data"]["is_owner"])

        # Publish via global module-level desk.event_bus.publish (as roundtable.py does!)
        event_bus.publish("roundtable.turn", {"roundtable_id": "rt-demo", "actor": "backend"})
        ev = _read_sse_event(resp)
        self.assertEqual(ev["event"], "roundtable.turn")
        self.assertEqual(ev["data"]["roundtable_id"], "rt-demo")

        # Publish allowance & presence events via Relay
        self.relay.event_bus.publish("allowance.updated", {"id": "codex", "status": "ok"}, owner_only=True)
        ev2 = _read_sse_event(resp)
        self.assertEqual(ev2["event"], "allowance.updated")
        self.assertGreater(int(ev2["id"]), int(ev["id"]))

        # Verify Relay.shutdown() returns promptly even while an SSE client is still connected!
        t0 = time.monotonic()
        self.relay.shutdown()
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(self.relay.event_bus.subscriber_count(), 0)

    def test_static_brand_saber_forms_and_live2d_traversal_guard(self):
        for route, name in (
            ("/saber-stage.js", "saber-stage.js"),
            ("/saber-pet.js", "saber-pet.js"),
            ("/live2d-bridge.js", "live2d-bridge.js"),
            ("/dynamic-island.js", "dynamic-island.js"),
            ("/allowances.js", "allowances.js"),
            ("/agents.js", "agents.js"),
        ):
            self.assertEqual(STATIC[route], name)

        st, ctype, raw = self._http("GET", "/dynamic-island.js")
        self.assertEqual(st, 200)
        self.assertIn("javascript", ctype)
        self.assertIn(b"avalonIsland", raw)

        # /saber-pet.js returns 200 when present in web/ and clean 404 when absent
        web_tmp = Path(self.tmp.name) / "web"
        web_tmp.mkdir()
        (web_tmp / "saber-pet.js").write_text("window.avalonSaberPet = {};\n", encoding="utf-8")
        with patch("desk.server.WEB", web_tmp):
            st_pet, ctype_pet, raw_pet = self._http("GET", "/saber-pet.js")
            self.assertEqual(st_pet, 200)
            self.assertIn("javascript", ctype_pet)
            self.assertIn(b"avalonSaberPet", raw_pet)
        empty_web = Path(self.tmp.name) / "empty-web"
        empty_web.mkdir()
        with patch("desk.server.WEB", empty_web):
            st_pet_missing, _, _ = self._http("GET", "/saber-pet.js")
            self.assertEqual(st_pet_missing, 404)

        expected_cutouts = (
            "/brand/saber-knight-cutout.webp",
            "/brand/saber-scholar-cutout.webp",
            "/brand/saber-traveler-cutout.webp",
            "/brand/saber-explorer-cutout.webp",
            "/brand/saber-poet-cutout.webp",
        )
        expected_saber = (
            "/brand/saber-knight-avatar.webp",
            "/brand/saber-knight-hero.webp",
            "/brand/saber-knight-oath.webp",
            "/brand/saber-knight-oath-avatar.webp",
            "/brand/saber-penguin-companion.webp",
            "/brand/saber-traveler.webp",
            "/brand/saber-scholar.webp",
            "/brand/saber-explorer.webp",
            "/brand/saber-poet.webp",
            *expected_cutouts,
            "/brand/sanctuary-backdrop-knight.webp",
            "/brand/sanctuary-backdrop-orbital.webp",
            "/brand/sanctuary-backdrop-poet.webp",
            "/brand/sanctuary-depth-knight.webp",
            "/brand/sanctuary-depth-orbital.webp",
            "/brand/sanctuary-depth-poet.webp",
        )
        for route in expected_saber:
            self.assertIn(route, BRAND_ASSETS)

        manifest_path = Path(__file__).resolve().parents[1] / "assets" / "brand" / "avalon" / "asset-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        char_urls = {item["web_url"]: item for item in manifest.get("character_assets", [])}
        for url in expected_cutouts:
            self.assertIn(url, char_urls)
            self.assertTrue(char_urls[url]["optional_local_asset"])
            self.assertEqual(char_urls[url].get("asset_kind"), "transparent-cutout")

        scene_urls = {item["web_url"]: item for item in manifest.get("scene_assets", [])}
        # Legacy knight backdrop & depth assets were physically removed in favor of pure-code WebGL2/CSS fallback.
        self.assertNotIn("/brand/sanctuary-backdrop-knight.webp", scene_urls)
        self.assertNotIn("/brand/sanctuary-depth-knight.webp", scene_urls)
        expected_scene_urls = (
            "/brand/sanctuary-backdrop-orbital.webp",
            "/brand/sanctuary-backdrop-poet.webp",
            "/brand/sanctuary-depth-orbital.webp",
            "/brand/sanctuary-depth-poet.webp",
        )
        for url in expected_scene_urls:
            self.assertIn(url, scene_urls)
            self.assertTrue(scene_urls[url]["optional_local_asset"])

        # Scene backdrops, 2.5D depth maps, and Saber transparent cutouts return 200 when present and 404 cleanly when absent
        brand_tmp = Path(self.tmp.name) / "brand"
        scenes_dir = brand_tmp / "scenes"
        scenes_dir.mkdir(parents=True)
        (scenes_dir / "sanctuary-backdrop-knight.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
        (scenes_dir / "sanctuary-depth-orbital.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
        saber_dir = brand_tmp / "characters" / "saber"
        saber_dir.mkdir(parents=True)
        for route in expected_cutouts:
            (saber_dir / route.rsplit("/", 1)[-1]).write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
        with patch("desk.server.BRAND_ROOT", brand_tmp):
            st, ctype, _ = self._http("GET", "/brand/sanctuary-backdrop-knight.webp")
            self.assertEqual((st, ctype), (200, "image/webp"))
            st_depth, ctype_depth, _ = self._http("GET", "/brand/sanctuary-depth-orbital.webp")
            self.assertEqual((st_depth, ctype_depth), (200, "image/webp"))
            st_missing, _, _ = self._http("GET", "/brand/sanctuary-backdrop-poet.webp")
            self.assertEqual(st_missing, 404)
            st_depth_missing, _, _ = self._http("GET", "/brand/sanctuary-depth-poet.webp")
            self.assertEqual(st_depth_missing, 404)
            for route in expected_cutouts:
                st_cut, ctype_cut, raw_cut = self._http("GET", route)
                self.assertEqual((st_cut, ctype_cut, raw_cut), (200, "image/webp", b"RIFF\x00\x00\x00\x00WEBP"), route)
            for route in expected_cutouts:
                (saber_dir / route.rsplit("/", 1)[-1]).unlink()
                st_cut_missing, _, _ = self._http("GET", route)
                self.assertEqual(st_cut_missing, 404, route)

        # Live2D safe relative path allowlist + traversal & symlink guards
        live2d_dir = brand_tmp / "live2d" / "saber"
        live2d_dir.mkdir(parents=True)
        (live2d_dir / "saber.model3.json").write_text('{"Version":3}', encoding="utf-8")
        (live2d_dir / "saber.moc3").write_bytes(b"MOC3")
        (live2d_dir / "texture.png").write_bytes(b"\x89PNG")
        (live2d_dir / "saber.atlas").write_text("atlas", encoding="utf-8")
        (live2d_dir / "saber.skel").write_bytes(b"SKEL")
        (live2d_dir / "evil.js").write_text("alert(1)", encoding="utf-8")
        outside = brand_tmp / "secret.json"
        outside.write_text('{"secret":true}', encoding="utf-8")
        if os.name != "nt":
            (live2d_dir / "link.json").symlink_to(outside)

        with patch("desk.server.BRAND_ROOT", brand_tmp):
            st, ctype, raw = self._http("GET", "/brand/live2d/saber/saber.model3.json")
            self.assertEqual((st, ctype), (200, "application/json; charset=utf-8"))
            self.assertEqual(json.loads(raw)["Version"], 3)

            st, ctype, _ = self._http("GET", "/brand/live2d/saber/saber.moc3")
            self.assertEqual((st, ctype), (200, "application/octet-stream"))
            st, ctype, _ = self._http("GET", "/brand/live2d/saber/texture.png")
            self.assertEqual((st, ctype), (200, "image/png"))
            st, ctype, _ = self._http("GET", "/brand/live2d/saber/saber.atlas")
            self.assertEqual((st, ctype), (200, "text/plain; charset=utf-8"))
            st, ctype, _ = self._http("GET", "/brand/live2d/saber/saber.skel")
            self.assertEqual((st, ctype), (200, "application/octet-stream"))

            # Missing file -> 404
            self.assertEqual(self._http("GET", "/brand/live2d/saber/missing.json")[0], 404)
            # Disallowed extension, traversal, hidden files, percent-encoding, symlinks -> 404
            for bad in (
                "/brand/live2d/saber/evil.js",
                "/brand/live2d/../secret.json",
                "/brand/live2d/saber/../../secret.json",
                "/brand/live2d/%2e%2e/secret.json",
                "/brand/live2d/.hidden.json",
                "/brand/live2d/saber/link.json",
            ):
                self.assertEqual(self._http("GET", bad)[0], 404, bad)
            self.assertFalse(is_allowed_live2d_path("/brand/live2d/../secret.json"))
            self.assertIsNone(resolve_live2d_asset("/brand/live2d/saber/link.json", brand_root=brand_tmp))

    def test_agents_and_edge_routes_with_graceful_fallback(self):
        # Owner-only enforcement
        for method, path, body in (
            ("GET", "/api/agents", None),
            ("POST", "/api/agents/sync", {"agent_id": "codex", "dry_run": True}),
            ("GET", "/api/edge/status", None),
        ):
            self.assertEqual(self._http(method, path, body)[0], 401)
            self.assertEqual(self._http(method, path, body, token=self.agent_token)[0], 403)

        # Graceful 200 fallback when optional sibling modules are absent
        with patch.dict(sys.modules, {"desk.agent_adapters": None, "desk.edge_client": None}):
            st, _, raw = self._http("GET", "/api/agents", token=self.owner_token)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["agents"], [])

            st, _, raw = self._http("POST", "/api/agents/sync", {"agent_id": "codex"}, token=self.owner_token)
            self.assertEqual(st, 200)
            self.assertFalse(json.loads(raw)["available"])

            st, _, raw = self._http("GET", "/api/edge/status", token=self.owner_token)
            self.assertEqual(st, 200)
            edge = json.loads(raw)
            self.assertEqual(edge["mode"], "local-only")
            self.assertFalse(edge["connected"])

        # Live route succeeds when module is installed
        st, _, raw = self._http("GET", "/api/agents", token=self.owner_token)
        self.assertEqual(st, 200)
        self.assertIn("agents", json.loads(raw))

    @staticmethod
    def _generate_localhost_cert(folder: Path):
        key_path = folder / "m.key"
        cert_path = folder / "m.pem"
        if shutil.which("openssl"):
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                 "-keyout", str(key_path), "-out", str(cert_path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=20,
            )
            return
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.x509.oid import NameOID
        except ImportError as exc:
            raise unittest.SkipTest("requires openssl CLI or cryptography package") from exc
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(private_key, hashes.SHA256())
        )
        key_path.write_bytes(
            private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    def test_mobile_https_allows_v2_routes_while_keeping_security_intact(self):
        folder = Path(self.tmp.name) / "mobile"
        folder.mkdir()
        self._generate_localhost_cert(folder)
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

        # Host & Bearer checks remain strictly enforced on all v2 routes
        self.assertEqual(req("GET", "/api/allowances", Host="bad.example")[0], 421)
        self.assertEqual(req("GET", "/api/allowances", Authorization="Bearer " + self.owner_token)[0], 401)
        self.assertEqual(req("GET", "/brand/live2d/../secret.json")[0], 404)

        st, _, _, set_cookie = req("POST", "/api/login", {"token": self.owner_token})
        self.assertEqual(st, 200)
        self.assertIn("; Secure", set_cookie)
        cookie = set_cookie.split(";")[0]

        self.assertEqual(req("GET", "/api/allowances", cookie=cookie)[0], 200)
        self.assertEqual(req("POST", "/api/allowances/refresh", {}, cookie=cookie)[0], 200)
        self.assertEqual(req("POST", "/api/allowances/refresh", {}, cookie=cookie, Origin="https://evil.example")[0], 403)
        self.assertEqual(req("GET", "/api/context-anatomy", cookie=cookie)[0], 200)
        self.assertEqual(req("POST", "/api/context-anatomy/analyze", {"text": "hello"}, cookie=cookie)[0], 200)
        self.assertEqual(req("GET", "/api/agents", cookie=cookie)[0], 200)
        self.assertEqual(req("GET", "/api/edge/status", cookie=cookie)[0], 200)
        st, ctype, raw, _ = req("GET", "/api/events/stream?once=1", cookie=cookie)
        self.assertEqual((st, ctype), (200, "text/event-stream"))
        self.assertIn(b"event: hello", raw)
        # Roundtable v2 verifications GET route passes Mobile HTTPS allowlist (business layer returns 404 for unknown ID).
        st, _, raw, _ = req("GET", f"/api/roundtables/{uuid.uuid4()}/verifications", cookie=cookie)
        self.assertEqual(st, 404)
        self.assertNotIn("手机工作区没有此入口".encode("utf-8"), raw)

    def test_service_mcp_http_port_supervision_and_unit_rendering(self):
        args = Namespace(
            state=Path("/tmp/state"),
            catalog=Path("/tmp/catalog.json"),
            port=8765,
            pair=False,
            feishu_config=None,
            worker=["backend=codex"],
            worker_catalog=[],
            model_gateway_config=Path("/tmp/models.json"),
            model_gateway_port=8771,
            mcp_http_port=8775,
        )
        progs = components(args)
        self.assertIn("mcp-http", progs)
        self.assertIn("desk.handoff_mcp", progs["mcp-http"])
        self.assertIn("serve-http", progs["mcp-http"])
        self.assertIn("8775", progs["mcp-http"])
        unit = render_unit(args)
        self.assertIn('"--mcp-http-port" "8775"', unit)

        # Port collision with relay or model-gateway is rejected cleanly
        args.mcp_http_port = 8765
        with self.assertRaises(ValueError):
            components(args)
        args.mcp_http_port = 8771
        with self.assertRaises(ValueError):
            components(args)

    def test_v24_font_and_chevron_brand_assets_cache_and_mime_headers(self):
        expected_fonts = (
            "/brand/fonts/InterVariable.woff2",
            "/brand/fonts/JetBrainsMono-Variable.woff2",
        )
        expected_chevrons = (
            "/brand/chevron-dark.svg",
            "/brand/chevron-light.svg",
        )
        for route in (*expected_fonts, *expected_chevrons):
            self.assertIn(route, BRAND_ASSETS)

        def fetch_with_headers(path, extra_headers=None):
            with closing(HTTPConnection("127.0.0.1", self.relay.server_port, timeout=5)) as conn:
                conn.request("GET", path, headers=extra_headers or {})
                resp = conn.getresponse()
                return (
                    resp.status,
                    resp.getheader("Content-Type", ""),
                    resp.getheader("Cache-Control", ""),
                    resp.getheader("ETag", ""),
                    resp.read(),
                )

        # HTML & JS remain strictly no-store
        st_html, _, cc_html, _, _ = fetch_with_headers("/")
        self.assertEqual(st_html, 200)
        self.assertEqual(cc_html, "no-store")
        st_js, _, cc_js, _, _ = fetch_with_headers("/app.js")
        self.assertEqual(st_js, 200)
        self.assertEqual(cc_js, "no-store")

        # Chevrons & self-hosted WOFF2 fonts serve with pure MIME (no charset) + ETag + revalidated public cache, and 404 cleanly if absent
        brand_tmp = Path(self.tmp.name) / "brand-v24"
        (brand_tmp / "fonts").mkdir(parents=True)
        (brand_tmp / "identity" / "icons").mkdir(parents=True)
        (brand_tmp / "fonts" / "InterVariable.woff2").write_bytes(b"wOF2\x00\x01\x00\x00")
        (brand_tmp / "identity" / "icons" / "chevron-dark.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
        (brand_tmp / "identity" / "icons" / "chevron-light.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")

        with patch("desk.server.BRAND_ROOT", brand_tmp):
            st_f, ct_f, cc_f, etag_f, raw_f = fetch_with_headers("/brand/fonts/InterVariable.woff2")
            self.assertEqual((st_f, ct_f, cc_f), (200, "font/woff2", "public, max-age=3600, must-revalidate"))
            self.assertTrue(etag_f.startswith('"') and etag_f.endswith('"'))
            self.assertTrue(raw_f.startswith(b"wOF2"))

            st_304, _, cc_304, etag_304, raw_304 = fetch_with_headers(
                "/brand/fonts/InterVariable.woff2",
                {"If-None-Match": etag_f},
            )
            self.assertEqual((st_304, cc_304, etag_304, raw_304), (304, "public, max-age=3600, must-revalidate", etag_f, b""))

            st_m, _, _, _, _ = fetch_with_headers("/brand/fonts/JetBrainsMono-Variable.woff2")
            self.assertEqual(st_m, 404)

            for ch in expected_chevrons:
                st_c, ct_c, cc_c, etag_c, _ = fetch_with_headers(ch)
                self.assertEqual((st_c, ct_c, cc_c), (200, "image/svg+xml", "public, max-age=3600, must-revalidate"), ch)
                self.assertTrue(etag_c.startswith('"') and etag_c.endswith('"'), ch)


if __name__ == "__main__":
    unittest.main()
