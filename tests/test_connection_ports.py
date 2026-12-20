"""The connection directory tests never open a listener or reach a real socket."""

import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from urllib.parse import parse_qs
import unittest
from unittest.mock import Mock, patch

from desk import connection_ports as ports
from desk.store import Fault


def _response(service, *, ok=True, status=200, body=None, media="application/json"):
    if body is None:
        body = json.dumps({"service": service, "ok": ok, "other": "private response text"}).encode()
    raw = (
        f"HTTP/1.1 {status} Response\r\nContent-Type: {media}\r\n"
        f"Content-Length: {len(body)}\r\nLocation: http://outside.invalid/ignored\r\n\r\n"
    ).encode() + body
    return Mock(makefile=Mock(return_value=io.BytesIO(raw)))


class ConnectionPortsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.server = SimpleNamespace(
            state=Path(temp.name),
            server_address=("127.0.0.1", 19301),
            store=SimpleNamespace(check_access=Mock(), owner_id="owner"),
            worker_only=False,
        )
        env = patch.dict("os.environ", {
            "RELAYDESK_MODEL_KEY": "", "RELAYDESK_MODEL_HOST": "", "RELAYDESK_MODEL_PORT": "",
            "HTTP_PROXY": "http://proxy.invalid", "HTTPS_PROXY": "http://proxy.invalid",
        })
        env.start()
        self.addCleanup(env.stop)
        sockets = patch("socket.create_connection", side_effect=AssertionError("unexpected connection"))
        self.connect = sockets.start()
        self.addCleanup(sockets.stop)

    def rows(self, check=False):
        method, path = ("POST", "/api/connections/check") if check else ("GET", "/api/connections")
        result = ports.handle(self.server, "owner", method, path, {})
        self.assertEqual([row["id"] for row in result["connections"]], ["workspace", "model", "mcp"])
        self.assertNotIn("private response text", json.dumps(result))
        self.assertNotIn("private-key", json.dumps(result))
        return result["connections"]

    def configure(self):
        self.server.model_gateway_key = "private-key" * 3
        self.server.model_gateway_port = 19302
        self.server.mcp_http_port = 19303

    def test_child_processes_receive_listener_overrides_but_no_profile(self):
        from desk.service import _endpoint_flags, _relay_command

        cfg = self.server.state / "custom.json"
        cfg.write_text(json.dumps({"host": "192.168.25.10", "port": 19309, "secret": "private-key"}))
        siblings = {
            "mcp-http": ["--port", "19303", "--host", "127.0.0.1"],
            "model-gateway": ["--config", str(cfg), "--port", "19302"],
        }
        expected = ["--mcp-http-port", "19303", "--model-gateway-port", "19302",
                    "--model-gateway-host", "192.168.25.10"]
        self.assertEqual(_endpoint_flags(siblings), expected)
        command = _relay_command(self.server.state, 19301, 15, "ready", siblings)
        self.assertEqual(command[-len(expected):], expected)
        self.assertNotIn(str(cfg), command)
        siblings["model-gateway"] += ["--host", "::1"]
        self.assertEqual(_endpoint_flags(siblings)[-1], "::1")
        self.assertFalse(_endpoint_flags({}))
        siblings["saber"] = ["-m", "saber_agent", "--port", "19304", "--node-name", "private"]
        command = _relay_command(self.server.state, 19301, 15, "ready", siblings)
        self.assertEqual(command[-2:], ["--saber-port", "19304"])
        self.assertNotIn("private", command)
        self.assertNotIn("--saber-port", _endpoint_flags(siblings))

    def test_sidecar_only_when_supervised_and_only_its_minimal_health_route(self):
        self.server.saber_port = 19304
        item = ports.handle(self.server, "owner", "GET", "/api/connections", {})["connections"][-1]
        self.assertEqual(item, {"id": "saber", "url": "http://127.0.0.1:19304/health",
                                "source": "saber_service", "status": "unchecked"})
        self.connect.assert_not_called()
        for payload, expected in (({"ok": True, "ready": True, "engine": "native-lite"}, "verified"),
                                  ({"ok": True, "ready": False, "engine": "native-lite"}, "mismatch"),
                                  ({"ok": True, "ready": True, "engine": "other"}, "mismatch")):
            sidecar = _response("", body=json.dumps(payload).encode())
            self.connect.side_effect = [_response("avalon-relaydesk"), sidecar]
            items = ports.handle(self.server, "owner", "POST", "/api/connections/check", {})["connections"]
            self.assertEqual(items[-1]["status"], expected)
            request = sidecar.sendall.call_args.args[0]
            self.assertTrue(request.startswith(b"GET /health HTTP/1.1"))
            self.assertNotIn(b"Authorization", request)
            self.assertNotIn(b"Cookie", request)
        self.server.authority = "m.example.invalid"
        self.rows()  # HTTPS owners do not see internal sidecar addresses.

    def test_workspace_events_and_byoa_instructions_do_not_advertise_a_fixed_mcp_port(self):
        web = Path(__file__).resolve().parents[1] / "web"
        for name in ("dynamic-island.js", "roundtable.js", "gateway.js"):
            self.assertNotIn("8775", (web / name).read_text(encoding="utf-8"))
        self.assertIn("工作台实时事件", (web / "dynamic-island.js").read_text(encoding="utf-8"))

    def test_adapter_defaults_apply_to_preview_and_sync_without_overriding_explicit_input(self):
        self.configure()
        self.server.model_gateway_host = "::"
        sync = {"agent_id": "codex", "dry_run": True}
        payload, _ = ports.agent_request(self.server, "/api/agents/sync", sync, "")
        defaults = {"gateway_host": "::1", "gateway_port": 19302, "mcp_url": "http://127.0.0.1:19303/mcp"}
        self.assertEqual(payload, sync | defaults)
        self.assertNotIn("gateway_port", sync)
        _, query = ports.agent_request(self.server, "/api/agents", {}, "alias=demo")
        self.assertEqual(parse_qs(query), {k: [str(v)] for k, v in (defaults | {"alias": "demo"}).items()})
        custom = "host=localhost&port=18001&mcp_url=http%3A%2F%2F127.0.0.1%3A18002%2Fmcp"
        self.assertEqual(ports.agent_request(self.server, "/api/agents", {}, custom)[1], custom)
        sync.update(gateway_port=18001, gateway_host="localhost", mcp_url="http://127.0.0.1:18002/mcp")
        self.assertEqual(ports.agent_request(self.server, "/api/agents/sync", sync, "")[0], sync)
        self.assertEqual(ports.agent_request(self.server, "/api/agents/restore", {}, ""), ({}, ""))

    def test_ide_gateway_guide_never_claims_a_preview_wrote_the_mcp_file(self):
        from desk import agent_adapters

        home = self.server.state
        path = home / ".cursor" / "mcp.json"
        options = {"home": home, "gateway_port": 19071, "alias": "group/daily",
                   "mcp_url": "http://127.0.0.1:19075/mcp"}
        preview = agent_adapters.sync_agent("cursor", mode="both", dry_run=True, **options)
        self.assertTrue(preview["changed"])
        self.assertFalse(preview["applied"])
        self.assertIn("仅预览", " ".join(preview["warnings"]))
        self.assertNotIn("已将 MCP 同步", " ".join(preview["warnings"]))
        self.assertFalse(path.exists())
        applied = agent_adapters.sync_agent("cursor", mode="both", dry_run=False, **options)
        self.assertTrue(applied["applied"])
        self.assertIn("已将 MCP 同步", " ".join(applied["warnings"]))
        self.assertIn("127.0.0.1:19075/mcp", path.read_text(encoding="utf-8"))
        self.assertNotIn("19071", path.read_text(encoding="utf-8"))
        again = agent_adapters.sync_agent("cursor", mode="both", dry_run=False, **options)
        self.assertFalse(again["applied"])
        self.assertIn("无需写入", " ".join(again["warnings"]))

    def test_antigravity_gateway_guide_apply_never_creates_or_reformats_mcp(self):
        from desk import agent_adapters

        home = self.server.state
        spec = agent_adapters.AGENT_MAP["antigravity"]
        path = home / spec["config_rel"]
        options = {"home": home, "gateway_port": 19071, "alias": "group/daily",
                   "mcp_url": "http://127.0.0.1:19075/mcp"}
        for existing in (None, b'{"keep":true}', b'{"incomplete":'):
            with self.subTest(existing=existing):
                if existing is not None:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(existing)
                before = set(home.rglob("*"))
                result = agent_adapters.sync_agent("antigravity", mode="gateway", dry_run=False, **options)
                self.assertFalse(result["applied"] or result["changed"] or result["synced"])
                self.assertEqual(result["diff"], "")
                self.assertEqual(result["gateway_guide"]["model"], "group/daily")
                self.assertIn("19071", result["gateway_guide"]["base_url"])
                self.assertIn("环境变量", " ".join(result["warnings"]))
                self.assertEqual(set(home.rglob("*")), before)
                if existing is not None:
                    self.assertEqual(path.read_bytes(), existing)
        path.write_bytes(b'{"keep":true}')
        applied = agent_adapters.sync_agent("antigravity", mode="both", dry_run=False, **options)
        self.assertTrue(applied["mcp_sync"]["applied"])
        self.assertIn("环境变量", " ".join(applied["warnings"]))
        written = json.loads(path.read_bytes())
        self.assertTrue(written["keep"])
        self.assertEqual(written["mcpServers"]["avalon-antigravity"]["serverUrl"], options["mcp_url"])
        self.assertNotIn("19071", str(written))

    def test_agent_preview_distinguishes_a_candidate_and_rejects_a_changed_mcp_endpoint(self):
        path = "/api/agents/sync"
        request = {"agent_id": "codex", "mode": "both", "dry_run": True}
        self.server.mcp_http_port = None
        meta = ports.agent_response(self.server, path, request, "", {"ok": True})["mcp_connection"]
        self.assertEqual((meta["source"], meta["status"]), ("mcp_disabled", "candidate"))
        payload, _ = ports.agent_request(self.server, path, request, "")
        self.assertEqual(payload["mcp_url"], meta["url"])
        apply = request | {"dry_run": False, "expected_mcp_url": meta["url"]}
        payload, _ = ports.agent_request(self.server, path, apply, "")
        self.assertEqual(payload["mcp_url"], meta["url"])
        self.assertNotIn("expected_mcp_url", payload)
        self.server.mcp_http_port = 18483
        with self.assertRaises(Fault) as stale:
            ports.agent_request(self.server, path, apply, "")
        self.assertEqual(stale.exception.status, 409)
        with self.assertRaises(Fault) as invalid:
            ports.agent_request(self.server, path, request | {"dry_run": 0}, "")
        self.assertEqual(invalid.exception.status, 400)
        for payload, query, url in ((request | {"mcp_url": "https://custom.invalid/mcp"}, "", path),
                                    (request | {"mode": "gateway"}, "", path),
                                    ({}, "mcp_url=https://custom.invalid/mcp", "/api/agents")):
            self.assertEqual(ports.agent_response(self.server, url, payload, query, {}), {})
        self.connect.assert_not_called()

    def test_model_status_requires_the_matching_service_identity(self):
        self.configure()
        for payload in ({}, {"service": "another-server"}, {"routes": {"some-model": {}}}):
            with patch.object(ports.gateway_bridge, "_gateway_request", return_value=payload):
                self.assertFalse(ports.gateway_bridge.get_status(self.server)["running"])

    def test_explicit_service_is_checkable_even_without_a_shared_api_key(self):
        self.server.model_gateway_port = 19302
        self.connect.side_effect = [_response("avalon-relaydesk"), _response("avalon-model-gateway")]
        item = self.rows(True)[1]
        self.assertEqual(item, {"id": "model", "url": "http://127.0.0.1:19302/v1",
                                "status": "verified", "source": "gateway_service"})

    def test_read_only_directory_never_initializes_or_probes(self):
        workspace, model, mcp = self.rows()
        self.assertEqual(workspace["url"], "http://127.0.0.1:19301/")
        self.assertEqual(workspace["status"], "unchecked")
        self.assertEqual((model["url"], model["status"]), ("http://127.0.0.1:8771/v1", "candidate"))
        self.assertEqual((mcp["url"], mcp["status"]), ("http://127.0.0.1:8775/mcp", "candidate"))
        self.server.mcp_http_port = None
        self.assertEqual(self.rows()[2]["source"], "mcp_disabled")
        self.assertEqual(list(self.server.state.iterdir()), [])
        self.connect.assert_not_called()

    def test_authority_worker_and_method_restrictions_precede_every_check(self):
        for actor, worker in (("member", False), ("owner", True), ("", False)):
            self.server.worker_only = worker
            for method, path in (("POST", "/api/connections/check"), ("GET", "/api/connections")):
                with self.assertRaises(Fault) as fault:
                    ports.handle(self.server, actor, method, path, {})
                self.assertEqual(fault.exception.status, 403)
                self.server.store.check_access.assert_called_with(actor)
        self.server.worker_only = False
        for method, path, code in (
            ("POST", "/api/connections", 405),
            ("GET", "/api/connections/check", 405),
            ("POST", "/api/connections/unknown", 404),
        ):
            with self.assertRaises(Fault) as fault:
                ports.handle(self.server, "owner", method, path, {})
            self.assertEqual(fault.exception.status, code)
        for payload in ({"port": 19304}, {"host": "localhost"}, {"url": "http://other.invalid"}, [], "", 0):
            with self.assertRaises(Fault) as fault:
                ports.handle(self.server, "owner", "POST", "/api/connections/check", payload)
            self.assertEqual(fault.exception.status, 400)
        self.connect.assert_not_called()

    def test_live_listener_precedes_saved_gateway_settings_and_does_not_leak_credentials(self):
        self.configure()
        with patch.object(ports.gateway_bridge, "_managed_info", return_value=(True, 42, "::", 19309)):
            _, model, mcp = self.rows()
        self.assertEqual(model["url"], "http://[::1]:19309/v1")
        self.assertEqual(model["source"], "managed")
        self.assertEqual(mcp["url"], "http://127.0.0.1:19303/mcp")
        self.assertEqual(mcp["source"], "mcp_service")
        self.connect.assert_not_called()

    def test_explicit_checks_are_direct_local_credential_free_identity_requests(self):
        self.configure()
        self.server.model_gateway_host = "localhost"
        sockets = [_response(s) for s in ("avalon-relaydesk", "avalon-model-gateway", "avalon-mcp-http")]
        self.connect.side_effect = sockets
        self.assertEqual([row["status"] for row in self.rows(True)], ["verified"] * 3)
        self.assertEqual([call.args[0] for call in self.connect.call_args_list],
                         [("127.0.0.1", p) for p in (19301, 19302, 19303)])
        for call, sock in zip(self.connect.call_args_list, sockets):
            self.assertLessEqual(call.args[1], 1)
            request = b"".join(send.args[0] for send in sock.sendall.call_args_list).lower()
            self.assertTrue(request.startswith(b"get /healthz http/1.1\r\n"))
            for forbidden in (b"authorization", b"private-key", b"cookie", b"proxy.invalid"):
                self.assertNotIn(forbidden, request)

    def test_missing_gateway_and_mcp_are_never_probed(self):
        self.connect.side_effect = [_response("avalon-relaydesk")]
        self.assertEqual([r["status"] for r in self.rows(True)], ["verified", "candidate", "candidate"])
        self.assertEqual(self.connect.call_count, 1)

    def test_non_loopback_and_invalid_settings_do_not_make_requests(self):
        self.configure()
        self.server.authority = "mobile.example:8443"
        self.server.model_gateway_host = "192.168.25.10"
        self.server.mcp_http_port = True
        workspace, model, mcp = self.rows(True)
        self.assertEqual(workspace["url"], "https://mobile.example:8443/")
        self.assertEqual(model["status"], "non_loopback")
        self.assertEqual(mcp["status"], "invalid")
        self.server.authority = "private-key@mobile.example"
        self.server.model_gateway_host = "localhost:19302/private-key"
        self.assertEqual([r["status"] for r in self.rows(True)], ["invalid"] * 3)
        self.connect.assert_not_called()

    def test_unknown_identity_redirect_and_timeout_are_not_success(self):
        self.configure()
        self.connect.side_effect = [
            _response("avalon-model-gateway"),
            _response("avalon-model-gateway", status=302),
            TimeoutError("private response text"),
        ]
        self.assertEqual([r["status"] for r in self.rows(True)], ["mismatch", "mismatch", "unreachable"])
        self.assertEqual(self.connect.call_count, 3)

    def test_malformed_untrusted_or_excessive_payloads_do_not_escape(self):
        self.configure()
        self.connect.side_effect = [
            _response("avalon-relaydesk", ok=1),
            _response("avalon-model-gateway", body=b"{not json}"),
            _response("avalon-mcp-http", body=b" " * 5000 + b'{"ok":true,"service":"avalon-mcp-http"}'),
        ]
        self.assertEqual([r["status"] for r in self.rows(True)], ["mismatch"] * 3)

    def test_broken_gateway_profile_does_not_hide_other_addresses(self):
        directory = self.server.state / "model-profiles"
        directory.mkdir()
        (directory / "secrets.env").write_text("invalid private-key", encoding="utf-8")
        workspace, model, mcp = self.rows()
        self.assertEqual((workspace["status"], model["status"], mcp["status"]),
                         ("unchecked", "invalid", "candidate"))
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
