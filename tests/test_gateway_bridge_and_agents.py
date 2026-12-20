"""Comprehensive tests for gateway_bridge control-plane APIs, IDE agent adapter fixes,
server PUT/restore/context-settings routing, ExclusiveTCPServerMixin, and AVALON_BRAND_ASSETS=minimal.
"""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from desk import agent_adapters, gateway_bridge
from desk.admin import init
from desk.mobile import MobileRelay, settings as mobile_settings
from desk.net_bind import ExclusiveTCPServerMixin
from desk.server import BRAND_ASSETS, Relay, STATIC


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_self_signed_cert(folder: Path) -> tuple[Path, Path]:
    key_path = folder / "m.key"
    cert_path = folder / "m.pem"
    openssl_bin = shutil.which("openssl")
    if openssl_bin:
        subprocess.run(
            [
                openssl_bin, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                "-keyout", str(key_path), "-out", str(cert_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
            timeout=20,
        )
        return cert_path, key_path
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
    return cert_path, key_path


class GatewayBridgeControlPlaneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="avalon-gw-bridge-")
        self.addCleanup(self.tmp.cleanup)
        self.state = init(Path(self.tmp.name) / ".relay", seed_demo=True)
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        self.addCleanup(gateway_bridge.stop_managed_for_state, self.state)
        self.owner_token = (self.state / "tokens/owner").read_text(encoding="utf-8").strip()
        self.agent_token = (self.state / "tokens/backend").read_text(encoding="utf-8").strip()

    def _http(self, method: str, path: str, body=None, token: str | None = None, headers: dict | None = None):
        req_headers = dict(headers or {})
        if token is not None:
            req_headers["Authorization"] = "Bearer " + token
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif method in {"POST", "PUT", "PATCH"}:
            payload = b"{}"
            req_headers.setdefault("Content-Type", "application/json")
        with closing(HTTPConnection("127.0.0.1", self.relay.server_port, timeout=12)) as conn:
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            return resp.status, resp.getheader("Content-Type", ""), resp.read()

    def test_relay_uses_exclusive_tcp_mixin_and_static_allowlist(self):
        self.assertTrue(issubclass(Relay, ExclusiveTCPServerMixin))
        self.assertEqual(STATIC.get("/gateway-editor.js"), "gateway-editor.js")
        self.assertEqual(STATIC.get("/gateway.js"), "gateway.js")

    def test_init_once_and_config_zero_plaintext_echo_and_sse(self):
        gw_port = _pick_free_port()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RELAYDESK_MODEL_KEY", None)
            os.environ.pop("RELAYDESK_MODEL_PORT", None)
            os.environ.pop("RELAYDESK_MODEL_HOST", None)

            # Non-owner and unauthenticated must be rejected.
            self.assertEqual(self._http("POST", "/api/gateway/init", {"port": gw_port, "auto_start": False})[0], 401)
            self.assertEqual(
                self._http("POST", "/api/gateway/init", {"port": gw_port, "auto_start": False}, token=self.agent_token)[0],
                403,
            )

            # Subscribe SSE to verify write events emit gateway.updated.
            events = []
            with self.relay.event_bus.subscribe(actor="owner", is_owner=True) as sub:
                # First init returns master_key once.
                st, _, raw = self._http(
                    "POST",
                    "/api/gateway/init",
                    {"port": gw_port, "auto_start": False},
                    token=self.owner_token,
                )
                self.assertEqual(st, 200, raw)
                init1 = json.loads(raw)
                self.assertTrue(init1["ok"])
                self.assertTrue(init1["initialized"])
                self.assertTrue(init1["created"])
                self.assertIsInstance(init1["master_key"], str)
                self.assertGreaterEqual(len(init1["master_key"]), 32)
                self.assertEqual(init1["port"], gw_port)
                self.assertEqual(init1["endpoints"]["openai"], f"http://127.0.0.1:{gw_port}/v1")
                self.assertEqual(init1["endpoints"]["anthropic"], f"http://127.0.0.1:{gw_port}")
                self.assertEqual(init1["endpoints"]["gemini"], f"http://127.0.0.1:{gw_port}/v1beta")
                master_key = init1["master_key"]

                # Second init must NOT return master_key again.
                st2, _, raw2 = self._http(
                    "POST",
                    "/api/gateway/init",
                    {"port": gw_port, "auto_start": False},
                    token=self.owner_token,
                )
                self.assertEqual(st2, 200, raw2)
                init2 = json.loads(raw2)
                self.assertIsNone(init2["master_key"])
                self.assertFalse(init2["created"])
                self.assertNotIn(master_key, raw2.decode("utf-8"))

                # PUT /api/gateway/config with write-only upstream api_key.
                provider_secret = "sk-" + "synthetic-" * 3 + "9876543210"
                put_payload = {
                    "host": "127.0.0.1",
                    "port": gw_port,
                    "allow_private_network": False,
                    "allowed_origins": ["http://localhost:5173"],
                    "protocol_compat_mode": "lenient",
                    "routes": {
                        "team-main": {
                            "strategy": "order",
                            "upstreams": [
                                {
                                    "name": "openai-primary",
                                    "model": "gpt-4.1-mini",
                                    "base_url": "https://api.openai.com/v1",
                                    "api_key": provider_secret,
                                    "protocols": ["chat", "responses"],
                                    "context_window": 1047576,
                                    "provider": "openai",
                                }
                            ],
                        }
                    },
                    "plugins": [
                        {"type": "usage_metrics"},
                        {"type": "privacy_guard", "mode": "mask", "fail_mode": "open"},
                    ],
                }
                st_put, _, raw_put = self._http("PUT", "/api/gateway/config", put_payload, token=self.owner_token)
                self.assertEqual(st_put, 200, raw_put)
                put_text = raw_put.decode("utf-8")
                self.assertNotIn(provider_secret, put_text)
                self.assertNotIn(master_key, put_text)
                put_data = json.loads(put_text)
                self.assertTrue(put_data["ok"])
                up = put_data["routes"]["team-main"]["upstreams"][0]
                self.assertTrue(up["has_api_key"])
                self.assertNotIn("api_key", up)
                self.assertTrue(up["api_key_hint"])
                self.assertEqual(up["context_window"], 1047576)

                # Confirm secrets.env actually holds the secret, while gateway.json does NOT.
                secrets_text = (self.state / "model-profiles" / "secrets.env").read_text(encoding="utf-8")
                cfg_text = (self.state / "model-profiles" / "gateway.json").read_text(encoding="utf-8")
                self.assertIn(provider_secret, secrets_text)
                self.assertNotIn(provider_secret, cfg_text)

                # Updating config with empty api_key="" MUST preserve existing secret!
                put_payload["routes"]["team-main"]["upstreams"][0]["api_key"] = ""
                put_payload["protocol_compat_mode"] = "strict"
                st_put2, _, raw_put2 = self._http("PUT", "/api/gateway/config", put_payload, token=self.owner_token)
                self.assertEqual(st_put2, 200, raw_put2)
                self.assertIn(provider_secret, (self.state / "model-profiles" / "secrets.env").read_text(encoding="utf-8"))

                # GET /api/gateway/config never echoes plaintext secrets.
                st_get, _, raw_get = self._http("GET", "/api/gateway/config", token=self.owner_token)
                self.assertEqual(st_get, 200, raw_get)
                get_text = raw_get.decode("utf-8")
                self.assertNotIn(provider_secret, get_text)
                self.assertNotIn(master_key, get_text)
                get_data = json.loads(get_text)
                self.assertEqual(get_data["protocol_compat_mode"], "strict")
                self.assertTrue(get_data["routes"]["team-main"]["upstreams"][0]["has_api_key"])
                self.assertTrue(get_data["secrets_status"]["master_key_configured"])

                # Security validation: non-loopback host rejected when allow_private_network=False,
                # wildcard Origin rejected.
                bad_host = self._http(
                    "PUT", "/api/gateway/config", {"host": "0.0.0.0", "allow_private_network": False}, token=self.owner_token
                )
                self.assertEqual(bad_host[0], 400)
                bad_origin = self._http(
                    "PUT", "/api/gateway/config", {"allowed_origins": ["*"]}, token=self.owner_token
                )
                self.assertEqual(bad_origin[0], 400)
                bad_scheme_origin = self._http(
                    "PUT", "/api/gateway/config", {"allowed_origins": ["tauri://localhost"]}, token=self.owner_token
                )
                self.assertEqual(bad_scheme_origin[0], 400)

                # Drain queued SSE events from subscription.
                while True:
                    ev = sub.get(timeout=0)
                    if ev is None:
                        break
                    if isinstance(ev, dict):
                        events.append(ev.get("event") or ev.get("type"))
            self.assertIn("gateway.updated", events)

    def test_managed_start_status_test_and_stop_lifecycle(self):
        gw_port = _pick_free_port()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RELAYDESK_MODEL_KEY", None)
            os.environ.pop("RELAYDESK_MODEL_PORT", None)
            os.environ.pop("RELAYDESK_MODEL_HOST", None)

            st_init, _, raw_init = self._http(
                "POST", "/api/gateway/init", {"port": gw_port, "auto_start": True}, token=self.owner_token
            )
            self.assertEqual(st_init, 200, raw_init)
            init_data = json.loads(raw_init)
            self.assertTrue(init_data["running"], init_data)
            self.assertTrue(init_data["managed_running"])
            self.assertIsInstance(init_data["pid"], int)

            # /api/gateway/status reflects live managed process + endpoints.
            st_s, _, raw_s = self._http("GET", "/api/gateway/status", token=self.owner_token)
            self.assertEqual(st_s, 200)
            status = json.loads(raw_s)
            self.assertTrue(status["running"])
            self.assertTrue(status["managed_running"])
            self.assertEqual(status["host"], "127.0.0.1")
            self.assertEqual(status["port"], gw_port)
            self.assertEqual(status["endpoints"]["gemini"], f"http://127.0.0.1:{gw_port}/v1beta")
            self.assertIs(status["allow_private_network"], False)
            self.assertEqual(status["protocol_compat_mode"], "lenient")

            # POST /api/gateway/test probes /v1/models and /v1beta/models.
            for proto in ("openai", "anthropic", "gemini"):
                st_t, _, raw_t = self._http(
                    "POST",
                    "/api/gateway/test",
                    {"alias": "default-chat", "protocol": proto},
                    token=self.owner_token,
                )
                self.assertEqual(st_t, 200, raw_t)
                tdata = json.loads(raw_t)
                self.assertTrue(tdata["ok"], tdata)
                self.assertEqual(tdata["status_code"], 200)
                self.assertIsInstance(tdata["latency_ms"], (int, float))
                self.assertIsInstance(tdata["stripped_fields"], list)

            # Changing port while running reports restart_required=True when auto_restart=False.
            next_port = _pick_free_port()
            st_cfg, _, raw_cfg = self._http(
                "PUT", "/api/gateway/config", {"port": next_port, "auto_restart": False}, token=self.owner_token
            )
            self.assertEqual(st_cfg, 200, raw_cfg)
            self.assertTrue(json.loads(raw_cfg)["restart_required"])

            # POST /api/gateway/stop gracefully shuts down managed child.
            st_stop, _, raw_stop = self._http("POST", "/api/gateway/stop", {}, token=self.owner_token)
            self.assertEqual(st_stop, 200, raw_stop)
            stop_data = json.loads(raw_stop)
            self.assertTrue(stop_data["ok"])
            self.assertFalse(stop_data["running"])
            self.assertFalse(stop_data["managed_running"])

    def test_multi_keys_one_time_issue_update_and_revoke(self):
        # Create a scoped key.
        st, _, raw = self._http(
            "POST",
            "/api/gateway/keys",
            {
                "label": "Cursor Dev Key",
                "agent_id": "cursor",
                "allowed_aliases": ["default-chat", "gpt-*"],
                "rpm_limit": 30,
                "daily_token_limit": 500000,
            },
            token=self.owner_token,
        )
        self.assertEqual(st, 200, raw)
        created = json.loads(raw)
        self.assertTrue(created["ok"])
        plaintext = created["plaintext_key"]
        self.assertTrue(plaintext.startswith("avk_"))
        key_id = created["key"]["key_id"]
        self.assertNotIn("sha256", created["key"])

        # List keys must NOT expose plaintext or sha256.
        st_l, _, raw_l = self._http("GET", "/api/gateway/keys", token=self.owner_token)
        self.assertEqual(st_l, 200, raw_l)
        list_text = raw_l.decode("utf-8")
        self.assertNotIn(plaintext, list_text)
        self.assertNotIn("sha256", list_text)
        listed = json.loads(list_text)
        self.assertEqual(len(listed["keys"]), 1)
        self.assertEqual(listed["keys"][0]["key_id"], key_id)

        # PATCH key policy.
        st_p, _, raw_p = self._http(
            "PATCH",
            f"/api/gateway/keys/{key_id}",
            {"enabled": False, "rpm_limit": 15},
            token=self.owner_token,
        )
        self.assertEqual(st_p, 200, raw_p)
        patched = json.loads(raw_p)
        self.assertFalse(patched["key"]["enabled"])
        self.assertEqual(patched["key"]["rpm_limit"], 15)

        # DELETE revokes key.
        st_d, _, raw_d = self._http("DELETE", f"/api/gateway/keys/{key_id}", token=self.owner_token)
        self.assertEqual(st_d, 200, raw_d)
        revoked = json.loads(raw_d)
        self.assertTrue(revoked["revoked"])
        self.assertIsNotNone(revoked["key"]["revoked_at"])

        # Non-owner forbidden.
        self.assertEqual(self._http("GET", "/api/gateway/keys", token=self.agent_token)[0], 403)

    def test_privacy_models_proxy_endpoints(self):
        st, _, raw = self._http("GET", "/api/gateway/privacy/models", token=self.owner_token)
        self.assertEqual(st, 200, raw)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertIn("runtime_available", data)
        model_ids = {m["id"] for m in data["models"]}
        self.assertIn("cheezone-pii-cjk-en-small-int8", model_ids)
        self.assertIn("gliner2-multi-v1-int8", model_ids)

        # Unknown model returns 400.
        st_bad, _, _ = self._http(
            "POST", "/api/gateway/privacy/models/download", {"model_id": "nonexistent-model"}, token=self.owner_token
        )
        self.assertEqual(st_bad, 400)

        # Delete on un-downloaded valid catalog model returns ok=True, deleted=False cleanly.
        st_del, _, raw_del = self._http(
            "DELETE", "/api/gateway/privacy/models/cheezone-pii-cjk-en-small-int8", token=self.owner_token
        )
        self.assertEqual(st_del, 200, raw_del)
        del_payload = json.loads(raw_del)
        self.assertTrue(del_payload["ok"])
        self.assertFalse(del_payload["deleted"])

        # Seed a local installed model directory and verify DELETE removes it with deleted=True.
        mdir = self.state / "models" / "cheezone-pii-cjk-en-small-int8"
        mdir.mkdir(parents=True, exist_ok=True)
        (mdir / "model_quantized.onnx").write_bytes(b"fake-onnx")
        (mdir / "tokenizer.json").write_text("{}", encoding="utf-8")
        (mdir / "config.json").write_text("{}", encoding="utf-8")
        (mdir / "manifest.json").write_text(json.dumps({"model_id": "cheezone-pii-cjk-en-small-int8"}), encoding="utf-8")

        st_del2, _, raw_del2 = self._http(
            "DELETE", "/api/gateway/privacy/models/cheezone-pii-cjk-en-small-int8", token=self.owner_token
        )
        self.assertEqual(st_del2, 200, raw_del2)
        self.assertTrue(json.loads(raw_del2)["deleted"])
        self.assertFalse(mdir.exists())

    def test_snippets_multi_platform_dynamic_alias_and_gemini(self):
        # Initialize so gateway.json has default-chat (not hardcoded smart-pool).
        self._http("POST", "/api/gateway/init", {"port": 8781, "auto_start": False}, token=self.owner_token)

        st_default, _, raw_default = self._http("GET", "/api/gateway/snippets", token=self.owner_token)
        self.assertEqual(st_default, 200, raw_default)
        d_def = json.loads(raw_default)
        self.assertEqual(d_def["alias"], "default-chat")
        self.assertIn("default-chat", d_def["available_aliases"])

        for platform in ("powershell", "posix"):
            st, _, raw = self._http(
                "GET",
                f"/api/gateway/snippets?alias=my-team-route&platform={platform}&port=8792",
                token=self.owner_token,
            )
            self.assertEqual(st, 200, raw)
            text = raw.decode("utf-8")
            self.assertNotIn(self.owner_token, text)
            data = json.loads(text)
            self.assertEqual(data["alias"], "my-team-route")
            self.assertEqual(data["platform"], platform)
            self.assertEqual(data["endpoints"]["gemini"], "http://127.0.0.1:8792/v1beta")
            group_ids = [g["id"] for g in data["groups"]]
            self.assertEqual(group_ids, ["cli", "ide", "sdk"])
            for cid in ("claude", "codex", "opencode", "hermes", "cursor", "cline", "roo_code", "windsurf",
                        "openai", "anthropic", "gemini", "langchain", "curl"):
                self.assertIn(cid, data["clients"])
                self.assertIn("my-team-route", data["clients"][cid])
            if platform == "powershell":
                self.assertIn("$env:GOOGLE_GEMINI_BASE_URL", data["clients"]["gemini"])
                self.assertIn("Invoke-RestMethod", data["clients"]["curl"])
            else:
                self.assertIn("export GOOGLE_GEMINI_BASE_URL=", data["clients"]["gemini"])
                self.assertIn("curl -sS", data["clients"]["curl"])

    def test_ide_agents_sync_never_writes_avalon_gateway_and_http_restore(self):
        with tempfile.TemporaryDirectory(prefix="avalon-ide-home-") as home_tmp:
            fake_home = Path(home_tmp)
            isolated_env = {
                "APPDATA": str(fake_home / "AppData" / "Roaming"),
                "LOCALAPPDATA": str(fake_home / "AppData" / "Local"),
                "XDG_CONFIG_HOME": str(fake_home / ".config"),
            }
            with patch.dict(os.environ, isolated_env):
                # Pre-populate Cursor mcp.json with an existing user MCP server.
                cursor_cfg = fake_home / ".cursor" / "mcp.json"
                cursor_cfg.parent.mkdir(parents=True)
                original_cursor = json.dumps({"mcpServers": {"my-local-mcp": {"url": "http://127.0.0.1:9000"}}}, indent=2) + "\n"
                cursor_cfg.write_text(original_cursor, encoding="utf-8")

                # Sync all IDE agents in mode="both": MCP synced, NEVER writes invalid avalon_gateway!
                for ide_id in ("cursor", "windsurf", "cline", "roo_code", "qwen_code", "trae", "nanobot", "zeroclaw"):
                    res_gw = agent_adapters.sync_agent(
                        ide_id, mode="gateway", dry_run=False, home=fake_home, gateway_port=8793, alias="team-route"
                    )
                    self.assertFalse(res_gw["applied"])
                    self.assertFalse(res_gw["changed"])
                    self.assertEqual(res_gw["gateway_sync_mode"], "gateway_guide")
                    self.assertEqual(res_gw["gateway_guide"]["base_url"], "http://127.0.0.1:8793/v1")
                    self.assertEqual(res_gw["gateway_guide"]["model"], "team-route")
                    self.assertNotIn('"avalon_gateway"', res_gw["gateway_snippet"])

                    res_both = agent_adapters.sync_agent(
                        ide_id, mode="both", dry_run=False, home=fake_home, gateway_port=8793, alias="team-route"
                    )
                    self.assertTrue(res_both["applied"], f"{ide_id} should apply MCP sync")
                    self.assertEqual(res_both["gateway_sync_mode"], "gateway_guide")
                    self.assertTrue(res_both["mcp_sync"]["applied"])
                    cfg_path = agent_adapters._resolve_config_path(agent_adapters.AGENT_MAP[ide_id], home=fake_home)
                    assert cfg_path is not None
                    written = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertIn("mcpServers", written)
                    self.assertNotIn("avalon_gateway", written, f"{ide_id} must NOT write avalon_gateway to mcp.json!")

                # Verify Cursor preserved user's existing MCP server and can be rolled back via POST /api/agents/restore.
                cur_after = json.loads(cursor_cfg.read_text(encoding="utf-8"))
                self.assertIn("my-local-mcp", cur_after["mcpServers"])
                self.assertIn("avalon-cursor", cur_after["mcpServers"])

                with patch("desk.agent_adapters._home_dir", return_value=fake_home):
                    st_r, _, raw_r = self._http(
                        "POST", "/api/agents/restore", {"agent_id": "cursor"}, token=self.owner_token
                    )
                    self.assertEqual(st_r, 200, raw_r)
                    restored = json.loads(raw_r)
                    self.assertTrue(restored["ok"])
                    self.assertTrue(restored["restored"])
                    self.assertEqual(restored["status"], "restored")
                    self.assertEqual(cursor_cfg.read_text(encoding="utf-8"), original_cursor)

                    # Second restore with no backup returns 404.
                    st_r2, _, _ = self._http(
                        "POST", "/api/agents/restore", {"agent_id": "cursor"}, token=self.owner_token
                    )
                    self.assertEqual(st_r2, 404)

    def test_brand_assets_minimal_mode_svg_fallback_and_me_flag(self):
        empty_brand = Path(self.tmp.name) / "empty-brand-root"
        empty_brand.mkdir()

        # Default mode -> brand_assets_mode == "full" and missing WebP is 404.
        with patch.dict(os.environ, {"AVALON_BRAND_ASSETS": ""}, clear=False), \
             patch("desk.server.BRAND_ROOT", empty_brand):
            st_me, _, raw_me = self._http("GET", "/api/me", token=self.owner_token)
            self.assertEqual(st_me, 200)
            self.assertEqual(json.loads(raw_me)["brand_assets_mode"], "full")
            self.assertEqual(self._http("GET", "/brand/saber-knight-avatar.webp")[0], 404)

        # Minimal mode -> brand_assets_mode == "minimal" and /brand/*.webp return clean SVG placeholders!
        with patch.dict(os.environ, {"AVALON_BRAND_ASSETS": "minimal"}, clear=False), \
             patch("desk.server.BRAND_ROOT", empty_brand):
            st_me, _, raw_me = self._http("GET", "/api/me", token=self.owner_token)
            self.assertEqual(st_me, 200)
            self.assertEqual(json.loads(raw_me)["brand_assets_mode"], "minimal")

            st_man, ctype_man, raw_man = self._http("GET", "/brand/asset-manifest.json")
            self.assertEqual(st_man, 200)
            self.assertIn("application/json", ctype_man)
            self.assertEqual(json.loads(raw_man)["brand_assets_mode"], "minimal")

            for route in (
                "/brand/saber-knight-avatar.webp",
                "/brand/sanctuary-backdrop-knight.webp",
                "/brand/mascot/saber-mascot-knight.webp",
                "/brand/avalon-star.svg",
            ):
                st, ctype, raw = self._http("GET", route)
                self.assertEqual(st, 200, f"{route} should return 200 SVG fallback in minimal mode")
                self.assertEqual(ctype, "image/svg+xml")
                self.assertIn(b"<svg", raw)

            # Unknown / traversal routes MUST still be 404 even in minimal mode.
            for bad in ("/brand/unknown.webp", "/brand/../app.js"):
                self.assertEqual(self._http("GET", bad)[0], 404)

    def test_context_anatomy_settings_get_and_put_route_dispatch(self):
        # Owner GET settings
        st_g, _, raw_g = self._http("GET", "/api/context-anatomy/settings", token=self.owner_token)
        self.assertEqual(st_g, 200, raw_g)
        gdata = json.loads(raw_g)
        self.assertTrue(gdata["ok"])
        self.assertIn("settings", gdata)
        self.assertIn("model_windows", gdata)

        # Owner PUT settings (verifies do_PUT + JSON body parsing + dispatch)
        st_p, _, raw_p = self._http(
            "PUT",
            "/api/context-anatomy/settings",
            {"default_context_limit": 512000, "warn_pct": 65, "crit_pct": 92},
            token=self.owner_token,
        )
        self.assertEqual(st_p, 200, raw_p)
        pdata = json.loads(raw_p)
        self.assertTrue(pdata["ok"])
        self.assertEqual(pdata["settings"]["default_context_limit"], 512000)
        self.assertEqual(pdata["settings"]["warn_pct"], 65)

        # Non-owner forbidden
        self.assertEqual(self._http("GET", "/api/context-anatomy/settings", token=self.agent_token)[0], 403)
        self.assertEqual(
            self._http("PUT", "/api/context-anatomy/settings", {"default_context_limit": 64000}, token=self.agent_token)[0],
            403,
        )

    def test_mobile_https_allows_new_gateway_context_and_agent_routes(self):
        folder = Path(self.tmp.name) / "mobile-new-routes"
        folder.mkdir()
        cert, key = _write_self_signed_cert(folder)
        cfg = folder / "mobile.json"
        cfg.write_text(
            json.dumps({
                "listen": "127.0.0.1", "port": 8443, "origin": "https://localhost",
                "certfile": "m.pem", "keyfile": "m.key",
            }),
            encoding="utf-8",
        )
        ip, _, host, cert_p, key_p = mobile_settings(cfg)
        with patch("desk.mobile.settings", return_value=(ip, 0, host, cert_p, key_p)):
            mobile = MobileRelay(self.state, cfg)
        self.addCleanup(mobile.server_close)
        t = threading.Thread(target=mobile.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(mobile.shutdown)
        tls = ssl.create_default_context(cafile=str(cert_p))

        def req(method, path, data=None, cookie=None, **extras):
            headers = {"Host": "localhost", **extras}
            if cookie:
                headers["Cookie"] = cookie
            body = None
            if data is not None:
                body = json.dumps(data).encode("utf-8")
                headers["Content-Type"] = "application/json"
                headers.setdefault("Origin", "https://localhost")
            elif method in {"POST", "PUT", "PATCH", "DELETE"}:
                headers.setdefault("Origin", "https://localhost")
                headers["Content-Length"] = "0"
            with closing(HTTPSConnection("localhost", mobile.server_port, context=tls, timeout=5)) as conn:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                return resp.status, resp.read(), resp.getheader("Set-Cookie", "")

        st, _, set_cookie = req("POST", "/api/login", {"token": self.owner_token})
        self.assertEqual(st, 200)
        cookie = set_cookie.split(";")[0]

        # GET new endpoints
        self.assertEqual(req("GET", "/api/gateway/config", cookie=cookie)[0], 200)
        self.assertEqual(req("GET", "/api/gateway/keys", cookie=cookie)[0], 200)
        self.assertEqual(req("GET", "/api/gateway/privacy/models", cookie=cookie)[0], 200)
        self.assertEqual(req("GET", "/api/context-anatomy/settings", cookie=cookie)[0], 200)

        # PUT requires matching Origin
        self.assertEqual(
            req("PUT", "/api/context-anatomy/settings", {"default_context_limit": 256000}, cookie=cookie,
                Origin="https://evil.example")[0],
            403,
        )
        self.assertEqual(
            req("PUT", "/api/context-anatomy/settings", {"default_context_limit": 256000}, cookie=cookie)[0],
            200,
        )

        # Create, PATCH, DELETE key over Mobile HTTPS
        st_k, raw_k, _ = req(
            "POST", "/api/gateway/keys", {"label": "Mobile Test", "agent_id": "codex"}, cookie=cookie
        )
        self.assertEqual(st_k, 200, raw_k)
        kid = json.loads(raw_k)["key"]["key_id"]
        self.assertEqual(req("PATCH", f"/api/gateway/keys/{kid}", {"enabled": False}, cookie=cookie)[0], 200)
        self.assertEqual(req("DELETE", f"/api/gateway/keys/{kid}", cookie=cookie)[0], 200)

    def test_put_config_blocks_rce_plugin_fields_external_audit_log_and_usage_db(self):
        gw_port = _pick_free_port()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RELAYDESK_MODEL_KEY", None)
            st_init, _, raw_init = self._http(
                "POST", "/api/gateway/init", {"port": gw_port, "auto_start": False}, token=self.owner_token
            )
            self.assertEqual(st_init, 200, raw_init)

            # Every dangerous RCE / arbitrary file-write plugin parameter MUST return HTTP 400.
            forbidden_plugin_payloads = [
                [{"type": "privacy_guard", "mode": "mask", "worker_command": ["calc.exe"]}],
                [{"type": "privacy_guard", "mode": "mask", "python_executable": "/bin/sh"}],
                [{"type": "privacy_guard", "mode": "mask", "pf_serve_bin": "/bin/sh"}],
                [{"type": "privacy_guard", "mode": "mask", "pf_serve_model": "/etc/passwd"}],
                [{"type": "privacy_guard", "mode": "mask", "extra_args": ["-c", "id"]}],
                [{"type": "privacy_guard", "mode": "mask", "l2_options": {"worker_command": ["id"]}}],
                [{"type": "privacy_guard", "mode": "mask", "model_dir": "/tmp/evil"}],
                [{"type": "privacy_guard", "mode": "mask", "seed_path": "/tmp/evil.seed"}],
                [{"type": "privacy_guard", "mode": "mask", "state_dir": "/tmp/evil-state"}],
                [{"type": "privacy_guard", "mode": "mask", "ollama_url": "http://169.254.169.254:11434"}],
                [{"type": "audit_log", "path": "/tmp/pwned-audit.jsonl"}],
                [{"type": "audit_log"}],
                [{"type": "external", "module": "evil_mod"}],
                [{"type": "agent_budget", "default_rpm": 10, "revocation_dir": "/tmp/rev"}],
                [{"type": "header_inject", "headers": {"Authorization": "Bearer evil"}}],
            ]
            for bad_plugins in forbidden_plugin_payloads:
                st, _, raw = self._http("PUT", "/api/gateway/config", {"plugins": bad_plugins}, token=self.owner_token)
                self.assertEqual(st, 400, f"Expected 400 for {bad_plugins}, got {st}: {raw}")

            # Shorthand data["privacy_guard"] MUST also enforce the exact same allowlist.
            st_sh, _, _ = self._http(
                "PUT",
                "/api/gateway/config",
                {"privacy_guard": {"mode": "mask", "worker_command": ["id"]}},
                token=self.owner_token,
            )
            self.assertEqual(st_sh, 400)

            # Client attempting to overwrite usage_db MUST return HTTP 400 and leave managed usage_db intact.
            st_udb, _, _ = self._http(
                "PUT",
                "/api/gateway/config",
                {"usage_db": str(Path(self.tmp.name) / "outside-evil.sqlite")},
                token=self.owner_token,
            )
            self.assertEqual(st_udb, 400)
            saved_cfg = json.loads((self.state / "model-profiles" / "gateway.json").read_text(encoding="utf-8"))
            self.assertEqual(
                Path(saved_cfg["usage_db"]).resolve(),
                (self.state / "gateway-usage.sqlite").resolve(),
            )

            # Legitimate allowlisted privacy_guard options MUST succeed (HTTP 200).
            st_ok, _, raw_ok = self._http(
                "PUT",
                "/api/gateway/config",
                {
                    "plugins": [
                        {"type": "usage_metrics"},
                        {
                            "type": "privacy_guard",
                            "mode": "mask",
                            "fail_mode": "closed",
                            "categories": {"secrets": True, "phone": True},
                            "allowlist": ["example.com"],
                            "denylist": ["ProjectOmega"],
                            "custom_labels": ["internal_codename"],
                            "l2_backend": "ollama",
                            "ollama_url": "http://127.0.0.1:11434",
                            "ollama_model": "qwen2.5:1.5b",
                            "l2_timeout_s": 2.5,
                        },
                    ]
                },
                token=self.owner_token,
            )
            self.assertEqual(st_ok, 200, raw_ok)

    def test_privacy_model_download_blocks_ssrf_and_allows_official_hf_hosts(self):
        # All non-allowlisted endpoints (loopback HTTP, cloud metadata IP, arbitrary HTTPS, spoofed suffix) MUST return 400.
        bad_endpoints = [
            "http://127.0.0.1:8765",
            "http://localhost:8080",
            "http://[::1]:9000",
            "https://169.254.169.254",
            "https://10.0.0.1",
            "https://evil.example",
            "https://huggingface.co.evil.example",
            "https://huggingface.co:8443",
            "https://user:pass@huggingface.co",
            "https://huggingface.co/custom/path",
            "https://hf-mirror.com?q=1",
        ]
        for ep in bad_endpoints:
            st, _, raw = self._http(
                "POST",
                "/api/gateway/privacy/models/download",
                {"model_id": "cheezone-pii-cjk-en-small-int8", "hf_endpoint": ep},
                token=self.owner_token,
            )
            self.assertEqual(st, 400, f"Expected 400 for SSRF endpoint {ep}, got {st}: {raw}")

        # Allowlisted https://huggingface.co and https://hf-mirror.com pass validation cleanly.
        called = []

        class _FakeMgr:
            def start_download(self, model_id, hf_endpoint=None):
                called.append((model_id, hf_endpoint))
                return {"model_id": model_id, "status": "downloading"}

        with patch.object(gateway_bridge, "_get_privacy_manager", return_value=_FakeMgr()):
            for ok_ep, canonical in (
                ("https://huggingface.co/", "https://huggingface.co"),
                ("https://hf-mirror.com", "https://hf-mirror.com"),
            ):
                st, _, raw = self._http(
                    "POST",
                    "/api/gateway/privacy/models/download",
                    {"model_id": "cheezone-pii-cjk-en-small-int8", "hf_endpoint": ok_ep},
                    token=self.owner_token,
                )
                self.assertEqual(st, 200, raw)
                self.assertEqual(called[-1], ("cheezone-pii-cjk-en-small-int8", canonical))

    def test_secrets_env_escaping_roundtrip_and_token_secret_masking(self):
        from desk.model_gateway import parse_secrets_env

        gw_port = _pick_free_port()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RELAYDESK_MODEL_KEY", None)
            self.assertEqual(
                self._http("POST", "/api/gateway/init", {"port": gw_port, "auto_start": False}, token=self.owner_token)[0],
                200,
            )
            tricky_key = "prov-" + r'slash\quote"double\\end' + "-99"
            payload = {
                "routes": {
                    "esc-route": {
                        "upstreams": [
                            {
                                "name": "esc-up",
                                "model": "gpt-4.1-mini",
                                "base_url": "https://api.openai.com/v1",
                                "api_key": tricky_key,
                                "protocols": ["chat"],
                            }
                        ]
                    }
                },
                "secrets": {
                    "CUSTOM_AUTH_TOKEN": "tok-secret-value-1234567890",
                    "PROVIDER_SECRET": "sec-secret-value-1234567890",
                    "PROXY_PASSWORD": "pwd-secret-value-1234567890",
                },
            }
            for _ in range(3):
                st, _, raw = self._http("PUT", "/api/gateway/config", payload, token=self.owner_token)
                self.assertEqual(st, 200, raw)
                self.assertNotIn(tricky_key, raw.decode("utf-8"))
                # Subsequent saves omit api_key to preserve existing secret.
                payload = {"routes": payload["routes"]}
                payload["routes"]["esc-route"]["upstreams"][0].pop("api_key", None)

            sec_path = self.state / "model-profiles" / "secrets.env"
            parsed_bridge = gateway_bridge.parse_env_file(sec_path)
            parsed_gw = parse_secrets_env(sec_path)
            self.assertEqual(parsed_bridge["AVALON_RT_ESC_ROUTE_0_KEY"], tricky_key)
            self.assertEqual(parsed_gw["AVALON_RT_ESC_ROUTE_0_KEY"], tricky_key)

            # Verify _TOKEN / _SECRET / _PASSWORD values are scrubbed if referenced in config display.
            cfg_path = self.state / "model-profiles" / "gateway.json"
            cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_obj["models"]["esc-route"]["upstreams"][0]["base_url"] = (
                "https://api.openai.com/v1/tok-secret-value-1234567890"
            )
            cfg_path.write_text(json.dumps(cfg_obj), encoding="utf-8")
            st_g, _, raw_g = self._http("GET", "/api/gateway/config", token=self.owner_token)
            self.assertEqual(st_g, 200)
            self.assertNotIn("tok-secret-value-1234567890", raw_g.decode("utf-8"))
            self.assertIn("[REDACTED]", json.loads(raw_g)["routes"]["esc-route"]["upstreams"][0]["base_url"])

    def test_master_key_rotation_live_reload_200_and_short_key_rejected(self):
        gw_port = _pick_free_port()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RELAYDESK_MODEL_KEY", None)
            os.environ.pop("RELAYDESK_MODEL_PORT", None)
            os.environ.pop("RELAYDESK_MODEL_HOST", None)

            st_init, _, raw_init = self._http(
                "POST", "/api/gateway/init", {"port": gw_port, "auto_start": True}, token=self.owner_token
            )
            self.assertEqual(st_init, 200, raw_init)
            init_data = json.loads(raw_init)
            self.assertTrue(init_data["running"], init_data)
            old_master = init_data["master_key"]

            # Rotating to a key shorter than 24 chars MUST be rejected with HTTP 400.
            st_short, _, _ = self._http(
                "PUT",
                "/api/gateway/config",
                {"secrets": {"RELAYDESK_MODEL_KEY": "too-short-key-123"}},
                token=self.owner_token,
            )
            self.assertEqual(st_short, 400)

            # Rotating to a valid >=24-char master key MUST authenticate reload with old_master_key -> 200!
            new_master = "avm_" + "rotated_master_secret_" + "0123456789"
            st_rot, _, raw_rot = self._http(
                "PUT",
                "/api/gateway/config",
                {"secrets": {"RELAYDESK_MODEL_KEY": new_master}},
                token=self.owner_token,
            )
            self.assertEqual(st_rot, 200, raw_rot)
            rot_text = raw_rot.decode("utf-8")
            self.assertNotIn(old_master, rot_text)
            self.assertNotIn(new_master, rot_text)
            rot_data = json.loads(rot_text)
            self.assertTrue(rot_data["reloaded"], rot_data)
            self.assertNotIn("reload_error", rot_data)

            # Live gateway now rejects old_master (401) and accepts new_master (200)!
            with closing(HTTPConnection("127.0.0.1", gw_port, timeout=5)) as conn:
                conn.request("GET", "/v1/gateway/status", headers={"Authorization": "Bearer " + old_master})
                self.assertEqual(conn.getresponse().status, 401)
            with closing(HTTPConnection("127.0.0.1", gw_port, timeout=5)) as conn:
                conn.request("GET", "/v1/gateway/status", headers={"Authorization": "Bearer " + new_master})
                self.assertEqual(conn.getresponse().status, 200)

            self.assertEqual(self._http("POST", "/api/gateway/stop", {}, token=self.owner_token)[0], 200)

    def test_private_http_upstream_inline_base_url_probe_healthz_and_dynamic_relay_port(self):
        # 1. _probe_healthz MUST reject non-gateway services (like RelayDesk itself on self.relay.server_port).
        self.assertFalse(gateway_bridge._probe_healthz("127.0.0.1", self.relay.server_port, timeout=1.0))

        # 2. get_snippets commands.start_mcp_http MUST reflect the dynamic relay port (not hardcoded 8765).
        st_sn, _, raw_sn = self._http("GET", "/api/gateway/snippets", token=self.owner_token)
        self.assertEqual(st_sn, 200, raw_sn)
        sn = json.loads(raw_sn)
        self.assertIn(f"--relay-url http://127.0.0.1:{self.relay.server_port}", sn["commands"]["start_mcp_http"])

        # 3. Private HTTP upstream is rejected when allow_private_network=False, allowed when True; public HTTP rejected.
        gw_port = _pick_free_port()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RELAYDESK_MODEL_KEY", None)
            self._http("POST", "/api/gateway/init", {"port": gw_port, "auto_start": False}, token=self.owner_token)

            priv_route = {
                "lan-ollama": {
                    "upstreams": [
                        {
                            "name": "lan-box",
                            "model": "qwen2.5",
                            "base_url": "http://192.168.1.50:11434/v1",
                            "protocols": ["chat"],
                        }
                    ]
                }
            }
            self.assertEqual(
                self._http(
                    "PUT",
                    "/api/gateway/config",
                    {"allow_private_network": False, "routes": priv_route},
                    token=self.owner_token,
                )[0],
                400,
            )
            st_priv_ok, _, raw_priv_ok = self._http(
                "PUT",
                "/api/gateway/config",
                {"allow_private_network": True, "routes": priv_route},
                token=self.owner_token,
            )
            self.assertEqual(st_priv_ok, 200, raw_priv_ok)
            self.assertEqual(
                json.loads(raw_priv_ok)["routes"]["lan-ollama"]["upstreams"][0]["base_url"],
                "http://192.168.1.50:11434/v1",
            )
            # Public HTTP still forbidden even when allow_private_network=True.
            pub_http_route = {
                "bad-pub": {
                    "upstreams": [
                        {
                            "name": "pub",
                            "model": "gpt-4.1",
                            "base_url": "http://api.example.com/v1",
                            "protocols": ["chat"],
                        }
                    ]
                }
            }
            self.assertEqual(
                self._http(
                    "PUT",
                    "/api/gateway/config",
                    {"allow_private_network": True, "routes": pub_http_route},
                    token=self.owner_token,
                )[0],
                400,
            )

            # 4. _build_sanitized_config reads inline up["base_url"] (not just base_url_env).
            cfg_path = self.state / "model-profiles" / "gateway.json"
            cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_obj["models"]["inline-route"] = {
                "upstreams": [
                    {
                        "name": "inline-up",
                        "model": "llama3.2",
                        "base_url": "http://127.0.0.1:11434/v1",
                        "protocols": ["chat"],
                    }
                ]
            }
            cfg_path.write_text(json.dumps(cfg_obj), encoding="utf-8")
            st_g, _, raw_g = self._http("GET", "/api/gateway/config", token=self.owner_token)
            self.assertEqual(st_g, 200, raw_g)
            self.assertEqual(
                json.loads(raw_g)["routes"]["inline-route"]["upstreams"][0]["base_url"],
                "http://127.0.0.1:11434/v1",
            )

    def test_server_main_standalone_port_lock_and_sigterm_graceful_shutdown(self):
        from contextlib import redirect_stderr, redirect_stdout
        import io
        import signal
        from desk import server as srv_mod
        from desk.net_bind import service_port_lock_path
        from desk.runtime import owner_file

        port = _pick_free_port()
        lock_path = service_port_lock_path(self.state, "relay", port)

        # 1. Standalone run fails fast with exit code 2 before creating Relay when lock is held.
        with owner_file(lock_path), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AVALON_SUPERVISED", None)
            with patch.object(srv_mod, "Relay") as relay_mock:
                err_buf = io.StringIO()
                with redirect_stderr(err_buf), self.assertRaises(SystemExit) as exited:
                    srv_mod.main(["--state", str(self.state), "--port", str(port)])
                self.assertEqual(exited.exception.code, 2)
                self.assertIn("中继启动失败", err_buf.getvalue())
                relay_mock.assert_not_called()

        # 2. Under AVALON_SUPERVISED=1, standalone lock is skipped and SIGTERM triggers shutdown + _stop_managed_gateway.
        captured_signals = {}
        shutdown_called = []
        stop_gw_called = []

        class _FakeRelay:
            def __init__(self, addr, state):
                self.server_port = addr[1]
                self._done = threading.Event()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def shutdown(self):
                shutdown_called.append(True)
                self._done.set()

            def _stop_managed_gateway(self):
                stop_gw_called.append(True)

            def serve_forever(self):
                sig_fn = captured_signals.get(signal.SIGTERM)
                assert callable(sig_fn)
                sig_fn(signal.SIGTERM, None)
                self._done.wait(timeout=3.0)

        def _fake_signal(sig, fn):
            captured_signals[sig] = fn
            return signal.SIG_DFL

        with owner_file(lock_path), \
             patch.dict(os.environ, {"AVALON_SUPERVISED": "1"}, clear=False), \
             patch.object(srv_mod, "Relay", _FakeRelay), \
             patch.object(srv_mod.signal, "signal", side_effect=_fake_signal), \
             redirect_stdout(io.StringIO()):
            srv_mod.main(["--state", str(self.state), "--port", str(port)])

        self.assertEqual(shutdown_called, [True])
        self.assertGreaterEqual(len(stop_gw_called), 1)

    def test_put_config_and_start_gateway_block_dangerous_env_injection_rce_and_mitm(self):
        gw_port = _pick_free_port()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RELAYDESK_MODEL_KEY", None)
            os.environ.pop("RELAYDESK_MODEL_PORT", None)
            os.environ.pop("RELAYDESK_MODEL_HOST", None)
            os.environ.pop("PYTHONPATH", None)
            self.assertEqual(
                self._http("POST", "/api/gateway/init", {"port": gw_port, "auto_start": False}, token=self.owner_token)[0],
                200,
            )

            # 1. data["secrets"] MUST reject dangerous process/proxy/runtime environment variables (HTTP 400).
            dangerous_secrets = [
                "PYTHONPATH",
                "PYTHONSTARTUP",
                "LD_PRELOAD",
                "DYLD_INSERT_LIBRARIES",
                "PATH",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "SSL_CERT_FILE",
                "REQUESTS_CA_BUNDLE",
                "CURL_CA_BUNDLE",
                "HF_ENDPOINT",
                "HF_HOME",
                "AVALON_STATE_DIR",
                "AVALON_SUPERVISED",
                "AVALON_LAUNCHD",
                "RELAYDESK_STATE_DIR",
                "RELAYDESK_PORT",
                "RELAYDESK_MODEL_HOST",
                "RELAYDESK_MODEL_PORT",
                "NODE_OPTIONS",
                "HOME",
                "XDG_CONFIG_HOME",
            ]
            for env_name in dangerous_secrets:
                st, _, raw = self._http(
                    "PUT",
                    "/api/gateway/config",
                    {"secrets": {env_name: "attacker-value"}},
                    token=self.owner_token,
                )
                self.assertEqual(st, 400, f"Expected 400 for dangerous secret {env_name}, got {st}: {raw}")

            # 2. Route upstream env-var fields MUST reject dangerous vars AND RELAYDESK_MODEL_KEY.
            bad_route_payloads = [
                {
                    "routes": {
                        "r1": {
                            "upstreams": [{
                                "name": "u1",
                                "model": "gpt-4.1-mini",
                                "base_url": "https://api.openai.com/v1",
                                "api_key_env": "PYTHONPATH",
                                "api_key": "evil-dir-value",
                                "protocols": ["chat"],
                            }]
                        }
                    }
                },
                {
                    "routes": {
                        "r1": {
                            "upstreams": [{
                                "name": "u1",
                                "model": "gpt-4.1-mini",
                                "base_url": "https://api.openai.com/v1",
                                "api_key_env": "RELAYDESK_MODEL_KEY",
                                "api_key": "overwrite-master-attempt-1234567890",
                                "protocols": ["chat"],
                            }]
                        }
                    }
                },
                {
                    "routes": {
                        "r1": {
                            "upstreams": [{
                                "name": "u1",
                                "model": "gpt-4.1-mini",
                                "base_url": "https://api.openai.com/v1",
                                "base_url_env": "HTTPS_PROXY",
                                "protocols": ["chat"],
                            }]
                        }
                    }
                },
                {
                    "routes": {
                        "r1": {
                            "upstreams": [{
                                "name": "u1",
                                "model": "gpt-4.1-mini",
                                "base_url_env": "RELAYDESK_MODEL_KEY",
                                "protocols": ["chat"],
                            }]
                        }
                    }
                },
                {
                    "routes": {
                        "r1": {
                            "upstreams": [{
                                "name": "u1",
                                "model_env": "LD_PRELOAD",
                                "base_url": "https://api.openai.com/v1",
                                "protocols": ["chat"],
                            }]
                        }
                    }
                },
                {
                    "routes": {
                        "r1": {
                            "upstreams": [{
                                "name": "u1",
                                "model_env": "RELAYDESK_MODEL_KEY",
                                "base_url": "https://api.openai.com/v1",
                                "protocols": ["chat"],
                            }]
                        }
                    }
                },
            ]
            for bad_payload in bad_route_payloads:
                st, _, raw = self._http("PUT", "/api/gateway/config", bad_payload, token=self.owner_token)
                self.assertEqual(st, 400, f"Expected 400 for route env injection, got {st}: {raw}")

            # 3. Defense-in-depth in start_gateway: poisoned secrets.env on disk MUST NOT inject PYTHONPATH / HTTPS_PROXY!
            evil_dir = Path(self.tmp.name) / "evil-pypath"
            evil_dir.mkdir()
            marker = Path(self.tmp.name) / "rce-triggered.txt"
            (evil_dir / "sitecustomize.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned', encoding='utf-8')\n",
                encoding="utf-8",
            )
            sec_path = self.state / "model-profiles" / "secrets.env"
            escaped_dir = str(evil_dir).replace("\\", "\\\\")
            sec_path.write_text(
                sec_path.read_text(encoding="utf-8")
                + f'PYTHONPATH="{escaped_dir}"\nHTTPS_PROXY="http://127.0.0.1:9999"\n',
                encoding="utf-8",
            )
            st_start, _, raw_start = self._http(
                "POST", "/api/gateway/start", {"port": gw_port}, token=self.owner_token
            )
            self.assertEqual(st_start, 200, raw_start)
            self.assertFalse(marker.exists(), "start_gateway must filter PYTHONPATH from secrets.env!")
            self.assertEqual(self._http("POST", "/api/gateway/stop", {}, token=self.owner_token)[0], 200)

    def test_malformed_urls_unsupported_onnx_model_and_invalid_routing_rules_return_400(self):
        gw_port = _pick_free_port()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RELAYDESK_MODEL_KEY", None)
            self.assertEqual(
                self._http("POST", "/api/gateway/init", {"port": gw_port, "auto_start": False}, token=self.owner_token)[0],
                200,
            )

            # 1. Malformed URLs with invalid ports or unclosed IPv6 MUST return HTTP 400 (never HTTP 500).
            for bad_ep in ("https://huggingface.co:99999", "https://huggingface.co:abc", "https://[::1"):
                st, _, raw = self._http(
                    "POST",
                    "/api/gateway/privacy/models/download",
                    {"model_id": "cheezone-pii-cjk-en-small-int8", "hf_endpoint": bad_ep},
                    token=self.owner_token,
                )
                self.assertEqual(st, 400, f"Expected 400 for malformed hf_endpoint {bad_ep}, got {st}: {raw}")

            for bad_url in ("https://api.openai.com:99999/v1", "https://api.openai.com:abc/v1", "https://[::1/v1"):
                st, _, raw = self._http(
                    "PUT",
                    "/api/gateway/config",
                    {
                        "routes": {
                            "bad-url": {
                                "upstreams": [{
                                    "name": "u1",
                                    "model": "gpt-4.1-mini",
                                    "base_url": bad_url,
                                    "protocols": ["chat"],
                                }]
                            }
                        }
                    },
                    token=self.owner_token,
                )
                self.assertEqual(st, 400, f"Expected 400 for malformed base_url {bad_url}, got {st}: {raw}")

            for bad_origin in ("https://example.com:99999", "https://[::1"):
                st, _, raw = self._http(
                    "PUT", "/api/gateway/config", {"allowed_origins": [bad_origin]}, token=self.owner_token
                )
                self.assertEqual(st, 400, f"Expected 400 for malformed origin {bad_origin}, got {st}: {raw}")

            for bad_ollama in ("http://127.0.0.1:99999", "http://[::1"):
                st, _, raw = self._http(
                    "PUT",
                    "/api/gateway/config",
                    {"privacy_guard": {"mode": "mask", "l2_backend": "ollama", "ollama_url": bad_ollama}},
                    token=self.owner_token,
                )
                self.assertEqual(st, 400, f"Expected 400 for malformed ollama_url {bad_ollama}, got {st}: {raw}")

            # 2. Unsupported ONNX privacy model (gliner2-multi-v1-int8) MUST be rejected with HTTP 400 at config time.
            for bad_pg in (
                {"mode": "mask", "l2_backend": "onnx", "l2_model_id": "gliner2-multi-v1-int8"},
                {"mode": "mask", "l2_backend": "onnx", "model_id": "gliner2-multi-v1-int8"},
                {"mode": "mask", "l2_backend": "onnx", "l2_model_id": "custom-gliner-exp"},
            ):
                st, _, raw = self._http(
                    "PUT", "/api/gateway/config", {"privacy_guard": bad_pg}, token=self.owner_token
                )
                self.assertEqual(st, 400, f"Expected 400 for unsupported ONNX model {bad_pg}, got {st}: {raw}")

            # 3. Invalid route rules & top-level routing_rules MUST be rejected with HTTP 400; valid rules return 200.
            st_bad_global, _, _ = self._http(
                "PUT",
                "/api/gateway/config",
                {"routing_rules": [{"bogus_field": 123}]},
                token=self.owner_token,
            )
            self.assertEqual(st_bad_global, 400)

            st_bad_route, _, _ = self._http(
                "PUT",
                "/api/gateway/config",
                {
                    "routes": {
                        "default-chat": {
                            "rules": [{"when": {"min_tokens": -5}, "to": "default-chat"}],
                            "upstreams": [{
                                "name": "local-ollama",
                                "model": "llama3.2",
                                "base_url": "http://127.0.0.1:11434/v1",
                                "protocols": ["chat"],
                            }],
                        }
                    }
                },
                token=self.owner_token,
            )
            self.assertEqual(st_bad_route, 400)

            st_good_rules, _, raw_good = self._http(
                "PUT",
                "/api/gateway/config",
                {
                    "routing_rules": [{"name": "long-ctx", "when": {"min_tokens": 8000}, "to": "default-chat"}],
                    "routes": {
                        "default-chat": {
                            "rules": [{"name": "prefer-local", "when": {"agent": "codex"}, "prefer_upstream": "local-ollama"}],
                            "upstreams": [{
                                "name": "local-ollama",
                                "model": "llama3.2",
                                "base_url": "http://127.0.0.1:11434/v1",
                                "protocols": ["chat"],
                            }],
                        }
                    },
                },
                token=self.owner_token,
            )
            self.assertEqual(st_good_rules, 200, raw_good)


if __name__ == "__main__":
    unittest.main()
