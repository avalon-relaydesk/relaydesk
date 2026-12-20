"""Owner edits should not break hand-written profiles, concurrent forms or a running gateway."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from desk import extensions, gateway_bridge as bridge, gateway_profiles as profiles
from desk.store import Fault


class GatewayProfileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.server = SimpleNamespace(state=self.root)
        self.profile = self.root / "model-profiles"
        self.env = self.profile / "secrets.env"
        self.cfg = self.profile / "gateway.json"
        self.meta = self.profile / "gateway-bridge.json"
        self.live = self.enterContext(patch.object(bridge, "_probe_healthz", return_value=False))
        self.request = self.enterContext(patch.object(bridge, "_gateway_request", return_value={"reloaded": True}))
        bridge.post_init(self.server, {"auto_start": False, "port": 17315}, environ={})

    def save(self, **data):
        return bridge.put_config(self.server, data, environ={})

    def local_config(self, **changes):
        payload = json.loads(self.cfg.read_bytes()) | changes
        self.cfg.write_bytes(profiles.encode_json(payload))

    def snapshot(self):
        return tuple(path.read_bytes() for path in [self.env, self.cfg, self.meta])

    def test_nested_corruption_blocks_unrelated_updates_before_any_writes(self):
        original = self.cfg.read_bytes()
        for overrides in [
            {"models": {"x": {"upstreams": {}}}}, {"models": {"x": {"upstreams": [False]}}},
            {"models": {"x": {"upstreams": [{"protocols": 1}]}}},
            {"models": {"x": {"protocols": ["chat", 2]}}},
            {"models": {"x": {"api_key_env": []}}}, {"models": {"x": {"rules": 12}}},
            {"models": {"x": {"retry_statuses": "429"}}}, {"plugins": [{"type": ["rate_limit"]}]},
        ]:
            with self.subTest(overrides=overrides):
                self.cfg.write_bytes(original)
                self.local_config(**overrides)
                before = self.snapshot()
                for run in (lambda: bridge.get_config(self.server, {}), lambda: self.save(protocol_compat_mode="strict")):
                    with self.assertRaises(Fault) as caught:
                        run()
                    self.assertEqual(caught.exception.status, 409)
                self.assertEqual(self.snapshot(), before)

    def test_catalog_checks_custom_secrets_before_lookup_preview_install_and_display(self):
        from desk import gateway_registry
        self.server.store = SimpleNamespace(check_access=lambda actor: None, owner_id="owner")
        self.server.worker_only = False
        plain = "sample-catalog-fixture"
        spec = {"schema": 1, "id": "local.fixture", "name": "本地", "description": plain, "version": "1.0.0",
                "providers": [{"id": "studio", "name": "测试", "base_url": "http://localhost:8111/v1",
                               "protocols": ["chat"]}]}
        change = {"kind": "extension", "id": spec["id"], "action": "install", "manifest": spec}
        extensions.save(self.server, {"change": change, "revision": extensions.snapshot(self.server, {})["revision"]}, {})
        self.env.write_bytes(self.env.read_bytes() + f'CUSTOM_TOKEN="{plain}"\n'.encode())
        self.assertNotIn(plain, json.dumps(bridge.get_config(self.server, {})))
        with patch.object(gateway_registry, "_read") as request:
            for endpoint, data in [("discover", {"source": "npm", "query": plain}), ("manifest", spec)]:
                with self.assertRaises(Fault) as caught:
                    bridge.handle(self.server, "owner", "POST", "/api/gateway/" + endpoint, data)
                self.assertEqual(caught.exception.status, 400)
                self.assertNotIn(plain, str(caught.exception))
            request.assert_not_called()
        with self.assertRaises(Fault) as caught:
            extensions.save(self.server, {"change": {**change, "action": "update", "manifest": {**spec, "version": "1.0.1"}},
                                          "revision": extensions.snapshot(self.server, {})["revision"]}, {})
        self.assertEqual(caught.exception.status, 400)

    def test_comment_and_existing_local_policy_preserved_during_provider_edit(self):
        local = b'# manual\r\n\r\nexport CUSTOM="test with spaces"  \r\nPATH=do-not-forward\r\n'
        self.env.write_bytes(local + self.env.read_bytes())
        self.local_config(usage_db="manual.sqlite")
        self.save(protocol_compat_mode="strict")
        self.assertTrue(self.env.read_bytes().startswith(local))
        self.assertEqual(json.loads(self.cfg.read_bytes())["usage_db"], "manual.sqlite")
        up = {"model": "fixture-v1", "name": "studio", "base_url": "http://localhost:8760/v1", "protocols": ["chat"]}
        self.save(revision=profiles.revision(self.root), change={
            "kind": "route", "action": "create", "alias": "studio", "route": {"upstreams": [up]}})
        self.assertTrue(self.env.read_bytes().startswith(local))
        self.assertFalse(bridge._is_safe_secret_env_name("PATH"))

    def test_busy_master_rotation_rolls_back_bytes_and_revision(self):
        self.live.return_value = True
        self.request.side_effect = bridge._GatewayHTTPError(409, "inflight")
        before = self.snapshot()
        rev = profiles.revision(self.root)
        with self.assertRaises(Fault) as caught:
            self.save(secrets={"RELAYDESK_MODEL_KEY": "temporary-rotation-value-12345"}, revision=rev)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(profiles.revision(self.root), rev)
        self.assertFalse(bridge.get_config(self.server, environ={})["pending_reload"])

    def test_saved_listener_is_not_replaced_by_old_running_port(self):
        with patch.object(bridge, "_managed_info", return_value=(True, 4, "127.0.0.1", 17315)):
            result = self.save(port=17316)
            self.assertEqual(result["port"], 17316)
            self.assertTrue(result["restart_required"])
            self.assertTrue(result["pending_reload"])
            self.save(protocol_compat_mode="strict")
            self.assertEqual(json.loads(self.meta.read_bytes())["port"], 17316)
            self.assertEqual(bridge.get_config(self.server, environ={})["port"], 17316)
            self.request.assert_not_called()

    def test_pending_change_blocks_paid_probe_until_reload(self):
        self.live.return_value = True
        self.request.side_effect = bridge._GatewayHTTPError(409, "inflight")
        self.assertTrue(self.save(protocol_compat_mode="strict")["pending_reload"])
        with patch.object(bridge, "_gateway_request_raw") as probe:
            with self.assertRaises(Fault) as caught:
                bridge.post_test(self.server, {"alias": "default-chat", "send_message": True}, environ={})
            self.assertEqual(caught.exception.status, 409)
            probe.assert_not_called()
        self.request.side_effect = None
        bridge.post_reload(self.server, {}, environ={})
        self.assertFalse(bridge.get_config(self.server, environ={})["pending_reload"])

    def test_manual_key_store_does_not_accidentally_issue_or_revoke_keys_in_default_store(self):
        self.local_config(keys_path="hand-managed-keys.json")
        for method in ("GET", "POST", "PATCH", "DELETE"):
            path = "/api/gateway/keys" + ("/example_id" if method in ("DELETE", "PATCH") else "")
            with self.subTest(method=method), self.assertRaises(Fault) as caught:
                bridge.handle_keys(self.server, method, path, {"label": "fixture", "agent_id": "test"}, environ={})
            self.assertEqual(caught.exception.status, 409)
        self.assertFalse((self.profile / "keys.json").exists())
        self.assertFalse((self.profile / "hand-managed-keys.json").exists())

    def test_public_config_runtime_and_snippets_dont_echo_manual_credential(self):
        secret = "example-private-binding-value"
        self.env.write_bytes(self.env.read_bytes() + f'CUSTOM_CRED="{secret}"\n'.encode())
        up = {"name": "old-" + secret, "model_env": "CUSTOM_CRED", "api_key_env": "CUSTOM_CRED",
              "base_url": "http://127.0.0.1/v1", "protocols": ["chat"]}
        self.local_config(models={"task-routing-production": up, secret: up})
        self.request.return_value = {"routes": {secret: up}, "recent": [{"alias": secret}]}
        cfg = bridge.get_config(self.server, environ={})
        self.assertTrue(cfg["route_readonly_reason"])
        self.assertIn("task-routing-production", cfg["routes"])
        for response in (cfg, bridge.get_status(self.server, environ={}), bridge.get_usage(self.server, environ={}),
                         bridge.get_snippets(self.server, environ={})):
            self.assertNotIn(secret, json.dumps(response))
        with self.assertRaises(Fault):
            bridge.get_snippets(self.server, "alias=" + secret, environ={})

    def test_same_revision_has_only_one_writer(self):
        rev = bridge._config_for_http(bridge.get_config(self.server, {}))["revision"]
        barrier = threading.Barrier(2)

        def install(name):
            barrier.wait(timeout=5)
            try:
                self.save(revision=rev, change={"kind": "extension", "action": "install", "id": name})
            except Fault as exc:
                return exc.status
            return 200

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(install, ["avalon.whale", "avalon.studio"]))
        self.assertCountEqual(results, [200, 409])
        self.assertEqual(len(json.loads((self.root / "extensions" / "installed.json").read_bytes())), 1)

    def test_legacy_names_do_not_collide_or_reuse_credentials_at_a_new_host(self):
        def route(address, key):
            return {"upstreams": [{"model": "fixture", "base_url": address, "api_key": key, "protocols": ["chat"]}]}
        routes = {"team-chat": route("https://first.example.invalid", "first-fixture-value"),
                  "team_chat": route("https://second.example.invalid", "second-fixture-value")}
        result = self.save(routes=routes)
        first, second = (result["routes"][name]["upstreams"][0] for name in routes)
        self.assertNotEqual(first["api_key_env"], second["api_key_env"])
        self.assertNotEqual(first["base_url_env"], second["base_url_env"])
        values = bridge.parse_env_file(self.env)
        self.assertEqual(values[first["api_key_env"]], "first-fixture-value")
        self.assertEqual(values[second["api_key_env"]], "second-fixture-value")
        before = self.snapshot()
        with self.assertRaises(Fault):
            self.save(routes={"team-chat": route("https://third.example.invalid", "")})
        self.assertEqual(before, self.snapshot())

    def test_removing_private_network_access_requires_adjusting_http_route(self):
        self.local_config(allow_private_network=True, models={"private": {
            "model": "sample", "base_url": "http://192.168.1.22:1234/v1", "protocols": ["chat"]}})
        before = self.snapshot()
        with self.assertRaises(Fault) as caught:
            self.save(allow_private_network=False)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.snapshot(), before)
        self.request.assert_not_called()
