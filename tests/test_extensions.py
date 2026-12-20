"""Owner catalog tests. No model process, network or real profile is used."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from desk import extensions, gateway_bridge as bridge, gateway_profiles as profiles, gateway_registry
from desk.store import Fault


PAGE = "avalon.workspace"
WHALE = "avalon.whale"
ROOT = "/api/extensions"


def template(**changes):
    return {"schema": 1, "id": "local.fixture", "version": "1.0.0", "name": "本地服务", "description": "本机使用",
            "providers": [{"name": "工作站", "id": "test", "base_url": "http://localhost:1234/v1",
                           "protocols": ["chat"]}], **changes}


class CatalogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.receipt = self.root / "extensions" / "installed.json"
        self.profile = self.root / "model-profiles"
        self.old = self.profile / "gateway-extensions.json"
        self.server = SimpleNamespace(state=self.root, worker_only=False,
                                      store=SimpleNamespace(check_access=Mock(), owner_id="owner"))
        self.probe = self.enterContext(patch.object(bridge, "_probe_healthz", return_value=False))
        self.request = self.enterContext(patch.object(bridge, "_gateway_request"))
        self.lookup = self.enterContext(patch.object(gateway_registry, "_read"))
        self.enterContext(patch.object(bridge, "start_gateway", side_effect=AssertionError("started gateway")))

    def call(self, method="GET", body=None, suffix="", actor="owner"):
        return extensions.handle(self.server, actor, method, ROOT + suffix, body or {})

    def change(self, action, key=PAGE, revision=None, **extra):
        if revision is None:
            revision = self.call()["revision"]
        return self.call("PUT", {"revision": revision, "change": {
            "kind": "extension", "action": action, "id": key, **extra,
        }})

    def reject(self, status, callback, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            callback(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return str(caught.exception)

    def item(self, response, key=PAGE):
        return next(entry for entry in response["items"] if entry["id"] == key)

    def test_empty_workspace_install_disable_restart_enable_remove_without_gateway(self):
        with patch.object(bridge, "gateway_settings_full", side_effect=AssertionError("read gateway settings")), \
                patch.object(bridge, "parse_env_file", side_effect=AssertionError("read secrets")):
            initial = self.call()
            self.assertEqual(list(self.root.iterdir()), [])
            page = self.item(initial)
            self.assertEqual((page["name"], page["type"], page["providers"]), ("协作速览", "page", []))
            self.assertFalse(page["installed"])
            result = self.change("install", revision=initial["revision"])
            self.assertTrue(self.item(result)["enabled"])
            self.assertNotEqual(result["revision"], initial["revision"])
            self.change("disable")
            self.server = SimpleNamespace(**vars(self.server))
            self.assertFalse(self.item(self.call())["enabled"])
            self.assertTrue(self.item(self.change("enable"))["enabled"])
            self.change("install", WHALE)
            self.assertFalse(self.item(self.change("uninstall"))["installed"])
            self.assertEqual(set(json.loads(self.receipt.read_bytes())), {WHALE})
            self.assertFalse(self.profile.exists())
            self.probe.assert_not_called()
            self.request.assert_not_called()
            self.lookup.assert_not_called()

    def test_role_and_method_checked_before_any_lookups(self):
        for actor, worker in (("agent", False), ("owner", True)):
            self.server.worker_only = worker
            for method, suffix in (("GET", ""), ("PUT", ""), ("POST", "/manifest"), ("POST", "/discover"),
                                   ("POST", "/translate")):
                self.reject(403, self.call, method, {"query": "fixture", "source": "npm"}, suffix, actor)
        self.server.worker_only = False
        self.reject(405, self.call, "DELETE")
        self.reject(405, self.call, "GET", {}, "/discover")
        self.reject(404, self.call, "POST", {}, "/run")
        self.assertFalse(list(self.root.iterdir()))
        self.lookup.assert_not_called()

    def test_snippets_prefer_actual_service_ports_and_allow_explicit_override(self):
        self.server.mcp_http_port = 19255
        self.server.server_port = 19888
        snippets = bridge.get_snippets(self.server, environ={})
        self.assertEqual(snippets["mcp_url"], "http://127.0.0.1:19255/mcp")
        self.assertIn(snippets["mcp_url"], json.dumps(snippets["mcp"]))
        self.assertIn("http://127.0.0.1:19888 --port 19255", snippets["commands"]["start_mcp_http"])
        self.assertEqual(bridge.get_snippets(self.server, "mcp_port=16123", environ={})["mcp_port"], 16123)
        self.server.mcp_http_port = None
        self.assertEqual(bridge.get_snippets(self.server, environ={})["mcp_port"], 8775)

    def test_migrate_on_write_and_never_resurrect_an_uninstalled_legacy_entry(self):
        self.profile.mkdir()
        receipt = {WHALE: {"version": "1.0.0", "enabled": False},
                   "local.fixture": {"manifest": template(), "enabled": False}}
        original = profiles.encode_json(receipt)
        self.old.write_bytes(original)
        current = self.call()
        self.assertTrue(self.item(current, WHALE)["installed"])
        self.assertFalse(self.receipt.exists())
        self.change("install", revision=current["revision"])
        self.assertEqual(json.loads(self.receipt.read_bytes()), receipt | {PAGE: {"version": "1.0.0", "enabled": True}})
        self.assertEqual(self.old.read_bytes(), original)
        for key in (PAGE, WHALE, "local.fixture"):
            self.change("uninstall", key)
        self.assertEqual(json.loads(self.receipt.read_bytes()), {})
        self.assertFalse(self.item(self.call(), WHALE)["installed"])
        self.receipt.write_bytes(b"{")
        self.reject(409, self.call)
        self.assertEqual(self.old.read_bytes(), original)

    def test_legacy_change_and_failed_migration_keep_previous_receipts_intact(self):
        self.profile.mkdir()
        self.old.write_bytes(profiles.encode_json({WHALE: {"version": "1.0.0", "enabled": False}}))
        stale = self.call()["revision"]
        original = profiles.encode_json({WHALE: {"version": "1.0.0", "enabled": True}})
        self.old.write_bytes(original)
        self.reject(409, self.change, "install", PAGE, stale)
        with patch.object(profiles, "atomic_write_bytes", side_effect=OSError("simulated disk failure")):
            self.reject(500, self.change, "install")
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.old.read_bytes(), original)
        self.assertTrue(self.item(self.call(), WHALE)["enabled"])

    def test_old_writer_during_first_migration_cannot_be_silently_superseded(self):
        self.profile.mkdir()
        self.old.write_bytes(b"{}")
        revision = self.call()["revision"]
        newer = profiles.encode_json({WHALE: {"version": "1.0.0", "enabled": False}})
        encode = profiles.encode_json

        def concurrent_legacy_write(data):
            self.old.write_bytes(newer)
            return encode(data)

        with patch.object(profiles, "encode_json", side_effect=concurrent_legacy_write):
            self.reject(409, self.change, "install", PAGE, revision)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.old.read_bytes(), newer)
        self.assertTrue(self.item(self.call(), WHALE)["installed"])

    def test_legacy_writer_excluded_through_first_replace_only(self):
        self.profile.mkdir()
        self.old.write_bytes(b"{}")
        guard = self.profile / "gateway-edit.sqlite"
        with profiles.owner_file(guard):
            self.reject(409, self.change, "install")
        self.assertFalse(self.receipt.exists())
        replace = profiles.atomic_write_bytes

        def during_replace(path, data, **kwargs):
            with self.assertRaises(profiles.OwnerBusy):
                with profiles.owner_file(guard):
                    self.fail("legacy writer acquired the lock during migration")
            return replace(path, data, **kwargs)

        with patch.object(profiles, "atomic_write_bytes", side_effect=during_replace) as write:
            self.change("install")
            write.assert_called_once()
        with profiles.owner_file(guard):
            self.assertFalse(self.item(self.change("disable"))["enabled"])
        self.assertEqual(self.old.read_bytes(), b"{}")

    def test_legacy_api_migration_reuses_held_writer_lock(self):
        self.profile.mkdir()
        self.old.write_bytes(b"{}")
        cfg = bridge.handle(self.server, "owner", "GET", "/api/gateway/config", {})
        result = bridge.handle(self.server, "owner", "PUT", "/api/gateway/config", {
            "revision": cfg["revision"], "change": {"kind": "extension", "action": "install", "id": PAGE}})
        self.assertTrue(self.item(result["extensions"])["enabled"])
        self.assertEqual(self.old.read_bytes(), b"{}")

    def test_no_gateway_reads_when_no_profile_exists_and_no_lock_coupling(self):
        with patch.object(bridge, "parse_env_file", side_effect=AssertionError("read missing profile")):
            spec = self.call("POST", template(), "/manifest")
            self.change("install", spec["id"], manifest=spec)
        self.assertFalse(self.profile.exists())
        self.probe.assert_not_called()
        with ThreadPoolExecutor(max_workers=1) as executor:
            with profiles.writing(self.root):
                result = executor.submit(self.change, "install").result(timeout=3)
        self.assertTrue(self.item(result)["enabled"])

    def test_discovery_parameters_and_registry_preview_are_checked_against_known_keys(self):
        secret = "fixture-known-secret"
        with patch.dict("os.environ", {"CUSTOM_TOKEN": secret}):
            self.reject(400, self.call, "POST", {"source": "npm", "query": secret}, "/discover")
            self.lookup.assert_not_called()
            self.lookup.return_value = {"name": "studio", "version": "1.0.0", "avalon": template(description=secret)}
            error = self.reject(400, self.call, "POST", {"source": "npm", "name": "studio",
                                                         "version": "1.0.0"}, "/discover")
            self.assertNotIn(secret, error)
            self.lookup.assert_called_once()
        self.assertFalse(self.receipt.exists())

    def test_translate_requires_a_gateway_revision_and_explicit_confirmation(self):
        bridge.post_init(self.server, {"auto_start": False}, environ={})
        self.probe.return_value = True
        self.request.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": "已翻译"}}]}
        old = bridge.handle(self.server, "owner", "GET", "/api/gateway/config", {})
        payload = {"alias": "default-chat", "description": "A public package", "confirm": True}
        self.reject(409, self.call, "POST", payload | {"revision": self.call()["revision"]}, "/translate")
        self.reject(400, self.call, "POST", payload | {"revision": old["revision"], "confirm": False}, "/translate")
        self.request.assert_not_called()
        self.change("install")
        for revision in (old["revision"], old["gateway_revision"]):
            result = self.call("POST", payload | {"revision": revision}, "/translate")
            self.assertEqual(result["translation"], "已翻译")
        self.assertEqual(self.request.call_count, 2)

    def test_broken_gateway_does_not_block_bundles_or_expose_local_content(self):
        self.change("install", "local.fixture", manifest=template(description="private-display-text"))
        self.profile.mkdir()
        broken = self.profile / "gateway.json"
        broken.write_bytes(b"{")
        result = self.change("install")
        self.assertTrue(self.item(result)["enabled"])
        self.assertNotIn("private-display-text", json.dumps(result))
        self.reject(409, self.call, "POST", {"query": "hello", "source": "npm"}, "/discover")
        self.reject(409, self.call, "POST", template(), "/manifest")
        self.lookup.assert_not_called()
        self.assertEqual(broken.read_bytes(), b"{")
        self.assertFalse(self.item(self.change("disable"))["enabled"])

    def test_live_credential_recheck_prevents_exposure_of_hand_named_credentials(self):
        value = "synthetic-credential-12345"
        spec = template(description=value)
        self.change("install", spec["id"], manifest=spec)
        self.profile.mkdir()
        (self.profile / "gateway.json").write_bytes(profiles.encode_json({"models": {"demo": {
            "model": "test", "base_url": "https://invalid.example", "protocols": ["chat"], "api_key_env": "CUSTOM",
        }}}))
        (self.profile / "secrets.env").write_text(f"CUSTOM={value}\n", encoding="utf-8")
        result = self.call()
        self.assertIn("已隐藏", result["warning"])
        self.assertNotIn(value, json.dumps(result))
        self.assertNotIn(spec["id"], json.dumps(result))
        for endpoint, payload in (("/manifest", spec), ("/discover", {"source": "npm", "query": value})):
            self.assertNotIn(value, self.reject(400, self.call, "POST", payload, endpoint))
        self.reject(400, self.change, "update", spec["id"], manifest=spec | {"version": "2.0.0"})
        self.assertTrue(self.item(self.change("install"))["enabled"])
        self.lookup.assert_not_called()

    def test_custom_secret_file_blocks_public_operations_but_keeps_bundles_offline(self):
        self.change("install", "local.fixture", manifest=template())
        self.profile.mkdir()
        cfg = {"models": {"demo": {"model": "m", "api_key_env": "PVT", "protocols": ["chat"]}}}
        (self.profile / "private.env").write_text("PVT=fixtureUnknownValue\n", encoding="utf-8")
        for path in ("private.env", "../secrets.env", "other/../secrets.env", "secrets.env ", []):
            with self.subTest(path=path):
                (self.profile / "gateway.json").write_bytes(profiles.encode_json(cfg | {"secrets_env": path}))
                query = {"source": "npm", "query": "fixtureUnknownValue"}
                self.reject(409, self.call, "POST", query, "/discover")
                self.reject(409, bridge.handle, self.server, "owner", "POST", "/api/gateway/discover", query)
                self.reject(409, self.call, "POST", template(), "/manifest")
                self.reject(409, self.call, "POST", {"revision": profiles.revision(self.root), "confirm": True,
                                                     "alias": "demo", "description": "public text"}, "/translate")
                self.reject(409, self.change, "enable", "local.fixture")
        result = self.change("install")
        self.assertTrue(self.item(result)["enabled"])
        self.assertNotIn("local.fixture", json.dumps(result))
        self.assertIn("warning", result)
        self.change("disable")
        self.change("uninstall")
        self.change("uninstall", "local.fixture")
        self.lookup.assert_not_called()
        self.probe.assert_not_called()
        self.request.assert_not_called()

    def test_custom_key_names_cover_shadowed_sources_and_translation_echo(self):
        self.profile.mkdir()
        cfg = {"models": {"demo": {"upstreams": [{"name": "test", "model": "m", "protocols": ["chat"],
                                                 "base_url": "https://fixture.invalid/v1", "api_key_env": "PVT"}]}}}
        (self.profile / "gateway.env").write_text("PVT=fixtureLegacyValue\n", encoding="utf-8")
        (self.profile / "secrets.env").write_text(
            "PVT=fixtureActiveValue\nRELAYDESK_MODEL_KEY=fixtureMasterValueLongEnough\n", encoding="utf-8")
        self.probe.return_value = True
        with patch.dict("os.environ", {"PVT": "fixtureProcessValue"}, clear=True):
            for path in ("secrets.env", "./secrets.env"):
                with self.subTest(path=path):
                    (self.profile / "gateway.json").write_bytes(profiles.encode_json(cfg | {"secrets_env": path}))
                    self.assertEqual(self.call("POST", template(), "/manifest"), template())
                    data = {"revision": profiles.revision(self.root), "confirm": True, "alias": "demo"}
                    for value in ("fixtureLegacyValue", "fixtureProcessValue", "fixtureActiveValue"):
                        self.reject(400, self.call, "POST", {"source": "npm", "query": value}, "/discover")
                        self.reject(400, self.call, "POST", template(description=value), "/manifest")
                        self.reject(400, self.call, "POST", data | {"description": value}, "/translate")
            self.lookup.assert_not_called()
            self.request.assert_not_called()
            self.request.return_value = {"choices": [{"message": {"content": "fixtureLegacyValue"}}]}
            error = self.reject(502, self.call, "POST", data | {"description": "Public text"}, "/translate")
            self.assertNotIn("fixtureLegacyValue", error)
            self.request.assert_called_once()

    def test_single_winner_and_no_gateway_revision_invalidation(self):
        revision = self.call()["revision"]
        gateway = profiles.revision(self.root)
        barrier = threading.Barrier(2)

        def install(key):
            barrier.wait(5)
            try:
                self.change("install", key, revision)
            except Fault as err:
                return err.status
            return 200

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(install, (PAGE, WHALE)), (200, 409))
        self.assertEqual(len(json.loads(self.receipt.read_bytes())), 1)
        self.assertEqual(profiles.revision(self.root), gateway)
        current = self.call()["revision"]
        bridge.post_init(self.server, {"auto_start": False}, environ={})
        self.assertEqual(self.call()["revision"], current)

    def test_old_client_cannot_overwrite_new_changes_with_stale_or_truncated_version(self):
        def legacy(method="GET", payload=None):
            return bridge.handle(self.server, "owner", method, "/api/gateway/config", payload or {})

        bridge.post_init(self.server, {"auto_start": False}, environ={})
        prior = legacy()
        self.change("install")
        change = {"kind": "extension", "id": PAGE, "action": "disable"}
        for token in (prior["revision"], prior["gateway_revision"], self.call()["revision"], ""):
            self.reject(409, legacy, "PUT", {"revision": token, "change": change})
        self.assertTrue(self.item(self.call())["enabled"])
        result = legacy("PUT", {"revision": prior["revision"], "protocol_compat_mode": "strict"})
        self.assertEqual(result["protocol_compat_mode"], "strict")
        updated = legacy("PUT", {"revision": result["revision"], "change": change})
        self.assertFalse(self.item(updated["extensions"])["enabled"])
        self.assertEqual(updated["extensions"]["revision"], self.call()["revision"])
