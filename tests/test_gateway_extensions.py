"""Declarative extensions, local profile transactions and opt-in metadata discovery."""
from contextlib import contextmanager
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib import error, parse

from desk import extensions as workspace
from desk import gateway_bridge as bridge
from desk import gateway_extensions as extensions
from desk import gateway_profiles as profiles
from desk import gateway_registry as registry
from desk.store import Fault


def manifest(**kwargs):
    return {
        "schema": 1, "id": "local.fixture", "name": "测试模板", "version": "1.9.0",
        "description": "仅用于回环服务的测试数据",
        "providers": [{"id": "fixture", "name": "测试服务", "protocols": ["chat", "responses"],
                       "model": "test-model", "base_url": "http://127.0.0.1:10001/v1/"}],
        **kwargs,
    }


class ExtensionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="avalon-extension-")
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.directory = self.state / "model-profiles"
        self.directory.mkdir()
        self.catalog = self.state / "extensions" / "installed.json"
        self.catalog.parent.mkdir()
        self.config = self.directory / "gateway.json"
        self.secrets = self.directory / "secrets.env"
        self.server = SimpleNamespace(state=self.state, worker_only=False,
                                      store=SimpleNamespace(owner_id="owner", check_access=Mock()))
        health = patch.object(bridge, "_probe_healthz", return_value=False)
        health.start()
        self.addCleanup(health.stop)
        network = patch.object(registry.request, "build_opener")
        self.opener = network.start().return_value
        self.addCleanup(network.stop)

    @contextmanager
    def fault(self, status):
        with self.assertRaises(Fault) as caught:
            yield
        self.assertEqual(caught.exception.status, status)

    def post(self, endpoint, data, *, actor="owner"):
        return bridge.handle(self.server, actor, "POST", "/api/gateway/" + endpoint, data)

    def edit(self, action, key="local.fixture", **extra):
        previous = bridge.handle(self.server, "owner", "GET", "/api/gateway/config", {})
        return bridge.handle(self.server, "owner", "PUT", "/api/gateway/config", {
            "revision": previous["revision"],
            "change": {"kind": "extension", "action": action, "id": key, **extra},
        })

    def initialize(self):
        return bridge.post_init(self.server, {"auto_start": False}, environ={})

    def installed(self, key="local.fixture"):
        return next(i for i in workspace.snapshot(self.server, {})["items"] if i["id"] == key)

    def test_preview_then_install_update_and_remove_does_not_touch_existing_routes(self):
        spec = self.post("manifest", manifest())
        self.assertFalse(self.catalog.exists())
        self.assertEqual(spec["providers"][0]["base_url"], "http://127.0.0.1:10001/v1")
        saved = self.edit("install", manifest=spec)
        self.assertTrue(saved["extension_saved"])
        self.assertFalse(saved["initialized"])
        self.assertFalse(self.secrets.exists())
        self.assertEqual(self.installed()["source"], "local")
        with self.fault(409):
            self.edit("install", manifest=spec)
        self.initialize()
        template = dict(self.installed()["providers"][0])
        template["provider"] = template.pop("id")
        bridge.put_config(self.server, {
            "revision": profiles.revision(self.state),
            "change": {"kind": "route", "action": "create", "alias": "fixture",
                       "route": {"upstreams": [template | {"api_key": "synthetic-test-only"}]}},
        }, environ={})
        before = self.config.read_bytes(), self.secrets.read_bytes()
        self.edit("disable")
        new = manifest(version="1.10.0")
        new["providers"][0]["base_url"] = "http://127.0.0.1:10002/v1"
        self.edit("update", manifest=new)
        self.assertFalse(self.installed()["enabled"])
        self.assertEqual(self.installed()["installed_version"], "1.10.0")
        self.assertEqual(self.installed()["providers"], new["providers"])
        for version in ("1.10.0", "1.9.0"):
            with self.fault(409):
                self.edit("update", manifest=manifest(version=version))
        self.edit("enable")
        self.assertTrue(self.installed()["enabled"])
        result = self.edit("uninstall")
        self.assertNotIn("local.fixture", {item["id"] for item in result["extensions"]["items"]})
        self.assertEqual(result["routes"]["fixture"]["upstreams"][0]["base_url"], template["base_url"])
        self.assertEqual(before, (self.config.read_bytes(), self.secrets.read_bytes()))
        self.assertNotIn("synthetic-test-only", json.dumps(result))
        self.opener.open.assert_not_called()

    def test_bundled_widget_upgrade_preserves_disabled_flag_and_rejects_replacement(self):
        key = "avalon.whale"
        with self.fault(400):
            self.edit("install", key, manifest=manifest())
        self.edit("install", key)
        self.edit("disable", key)
        self.assertEqual(self.installed(key)["type"], "widget")
        upgraded = extensions.BUNDLED[key] | {"version": "1.1.0"}
        with patch.dict(extensions.BUNDLED, {key: upgraded}):
            self.assertTrue(self.installed(key)["update"])
            before = self.catalog.read_bytes()
            with self.fault(409):
                self.edit("enable", key)
            self.assertEqual(self.catalog.read_bytes(), before)
            self.edit("update", key)
            self.assertFalse(self.installed(key)["update"])
            self.assertFalse(self.installed(key)["enabled"])
            self.edit("enable", key)
            self.assertTrue(self.installed(key)["enabled"])
            with self.fault(409):
                self.edit("update", key)
            self.edit("uninstall", key)
        self.assertFalse(self.installed(key)["installed"])
        self.assertFalse(self.config.exists())

    def assert_unavailable(self, key, version):
        before = self.catalog.read_bytes()
        rows = bridge.get_config(self.server, environ={})["extensions"]["items"]
        self.assertEqual(sum(row["id"] == key for row in rows), 1)
        item = next(row for row in rows if row["id"] == key)
        self.assertTrue(item["installed"])
        self.assertTrue(item["unavailable"])
        self.assertEqual(item["type"], "unavailable")
        self.assertEqual(item["installed_version"], version)
        self.assertEqual(item["version"], version)
        self.assertFalse(item["enabled"])
        self.assertFalse(item["update"])
        self.assertEqual(item["providers"], [])
        for action in ("install", "enable", "disable", "update"):
            with self.fault(409):
                self.edit(action, key)
        with self.fault(400):
            self.edit("update", key, manifest=manifest())
        self.assertEqual(self.catalog.read_bytes(), before)

    def test_removed_bundle_only_allows_uninstall_without_blocking_other_edits(self):
        key = "avalon.whale"
        version = extensions.BUNDLED[key]["version"]
        self.edit("install", key)
        self.assertTrue(bridge.get_status(self.server, environ={})["whale_enabled"])
        remaining = {k: v for k, v in extensions.BUNDLED.items() if k != key}
        with patch.dict(extensions.BUNDLED, remaining, clear=True):
            self.assert_unavailable(key, version)
            self.assertFalse(bridge.get_status(self.server, environ={}).get("whale_enabled"))
            self.assertTrue(self.initialize()["created"])
            self.edit("install", manifest=manifest())
            original = self.config.read_bytes(), self.secrets.read_bytes()
            self.edit("uninstall", key)
            self.assertNotIn(key, {row["id"] for row in workspace.snapshot(self.server, {})["items"]})
            self.assertTrue(self.installed()["enabled"])
            self.assertEqual(original, (self.config.read_bytes(), self.secrets.read_bytes()))
            with self.fault(400):
                self.edit("install", key)
        self.assertFalse(self.installed(key)["installed"])

    def test_downgrade_hides_provider_content_without_rewriting_the_receipt(self):
        key = "avalon.studio"
        newer = extensions.BUNDLED[key] | {"version": "1.10.0"}
        with patch.dict(extensions.BUNDLED, {key: newer}):
            self.edit("install", key)
        self.assert_unavailable(key, "1.10.0")
        self.assertTrue(json.loads(self.catalog.read_bytes())[key]["enabled"])
        with patch.dict(extensions.BUNDLED, {key: newer}):
            self.assertTrue(self.installed(key)["enabled"])
            self.assertTrue(self.installed(key)["providers"])
            self.edit("disable", key)
        self.assert_unavailable(key, "1.10.0")
        with patch.dict(extensions.BUNDLED, {key: newer | {"version": "1.11.0"}}):
            self.assertTrue(self.installed(key)["update"])
            self.edit("update", key)
            self.assertFalse(self.installed(key)["enabled"])
        self.edit("uninstall", key)
        self.assertFalse(self.installed(key)["installed"])

    def test_retired_namespace_cannot_introduce_manifest_content_or_forge_a_receipt(self):
        key = "avalon.retired"
        receipt = {"enabled": True, "version": "1.0.0"}
        for extra in ({}, {"manifest": manifest()}, receipt):
            with self.fault(400):
                self.edit("install", key, **extra)
        self.assertFalse(self.catalog.exists())
        for name, entry in (
            ("other.retired", receipt), ("avalon.", receipt), ("avalon...escape", receipt),
            ("avalon.<unsafe>", receipt), ("avalon.sk-syntheticcredential", receipt),
            (key, receipt | {"version": "bad"}), (key, receipt | {"enabled": 1}),
            (key, receipt | {"providers": []}), (key, receipt | {"name": "not trusted"}),
            (key, receipt | {"main": "code.js"}), (key, {"enabled": True, "manifest": manifest(id=key)}),
        ):
            with self.subTest(name=name, fields=list(entry)):
                raw = profiles.encode_json({name: entry})
                self.catalog.write_bytes(raw)
                with self.fault(409):
                    workspace.snapshot(self.server, {})
                self.assertEqual(raw, self.catalog.read_bytes())

    def test_manifest_limits_and_forbidden_fields_rejected_at_preview_and_write(self):
        p = manifest()["providers"][0]
        variants = [
            manifest(schema=True), manifest(id="avalon.deepseek"), manifest(version="1.0.0-beta"),
            manifest(providers=[]), manifest(providers=[p, p]), manifest(providers=[p] * 13),
            manifest(description="unsafe\u202etext"), manifest(name="<div>"), manifest(main="index.js"),
            manifest(name="Bearer syntheticvalue"), manifest(plugin_dir="not-allowed"),
        ]
        for fields in (
            {"base_url": "https://example.invalid/v1?key=secret"}, {"base_url": "https:///v1"},
            {"base_url": "https://user:password@example.invalid/v1"}, {"base_url": "file:///tmp/demo"},
            {"base_url": "https://example.invalid/../v1"}, {"base_url": "https://example.invalid/%2e/v1"},
            {"base_url": "http://192.168.1.1/v1"}, {"protocols": ["chat", "chat"]},
            {"protocols": ["unknown"]}, {"api_key": "opaque"}, {"model_env": "MODEL"},
            {"headers": {"X-Title": "wrong"}}, {"command": "inert"}, {"model": "line\nbreak"},
        ):
            variants.append(manifest(providers=[p | fields]))
        for index, spec in enumerate(variants):
            with self.subTest(index=index):
                with self.fault(400):
                    self.post("manifest", spec)
                with self.fault(400):
                    self.edit("install", manifest=spec)
                self.assertFalse(self.catalog.exists())
        with self.fault(400):
            self.edit("install", "local.different", manifest=manifest())
        self.opener.open.assert_not_called()

    def test_catalog_size_limit_does_not_block_an_update(self):
        with patch.object(extensions, "MAX_INSTALLED", 1):
            self.edit("install", manifest=manifest())
            with self.fault(400):
                self.edit("install", "avalon.whale")
            self.edit("update", manifest=manifest(version="2.0.0"))
            self.assertEqual(self.installed()["installed_version"], "2.0.0")

    def test_optimistic_concurrency_keeps_route_and_extension_edits_independent(self):
        self.initialize()
        old = profiles.revision(self.state)
        self.edit("install", manifest=manifest())
        before = self.config.read_bytes(), self.secrets.read_bytes(), self.catalog.read_bytes()
        self.assertEqual(old, profiles.revision(self.state))
        with self.fault(409):
            bridge.put_config(self.server, {"revision": old, "change": {
                "kind": "extension", "id": "local.fixture", "action": "uninstall"}}, environ={})
        self.assertEqual(before, (self.config.read_bytes(), self.secrets.read_bytes(), self.catalog.read_bytes()))
        bridge.put_config(self.server, {"revision": old, "port": 14444}, environ={})
        self.assertEqual(self.catalog.read_bytes(), before[2])
        old = profiles.revision(self.state)
        with self.fault(409):
            with profiles.reading(self.state):
                (self.directory / "gateway.env").write_bytes(b'LOCAL="fixture"\n')
        self.assertNotEqual(profiles.revision(self.state), old)

    def test_corrupt_or_oversized_profile_is_not_reinitialized(self):
        for raw in (b"[1]", b"{", b"\xff", b'{"models":{"a":{},"a":{}}}', b'{"models":[]}',
                    b'{"models":{"a":{}},"plugins":null}', b'{"models":{"a":{"weight":NaN}}}',
                    b'{"models":{"a":{"weight":1e999}}}', b" " * (profiles.PROFILE_LIMIT + 1)):
            with self.subTest(size=len(raw)):
                self.config.write_bytes(raw)
                with self.fault(409):
                    self.initialize()
                self.assertFalse(self.secrets.exists())
                self.assertEqual(self.config.read_bytes(), raw)

    def test_broken_catalog_is_preserved_without_blocking_gateway_edits(self):
        self.initialize()
        for raw in (b'{"local.bad":{}}', b'{"avalon.whale":{"enabled":1,"version":"1.0.0"}}',
                    b'{"avalon.whale":{"enabled":true,"version":"1.0.0","main":"code.js"}}'):
            with self.subTest(record=raw):
                self.catalog.write_bytes(raw)
                with self.fault(409):
                    workspace.snapshot(self.server, {})
                cfg = bridge.get_config(self.server, environ={})
                self.assertFalse(cfg["extensions"]["ok"])
                paused = cfg["routes"]["default-chat"]["paused"]
                bridge.put_config(self.server, {
                    "revision": cfg["revision"],
                    "change": {"kind": "route", "action": "resume" if paused else "pause", "alias": "default-chat"},
                }, environ={})
                self.assertIs(json.loads(self.config.read_bytes())["models"]["default-chat"]["paused"], not paused)
                self.assertEqual(self.catalog.read_bytes(), raw)

    def test_invalid_secrets_are_never_silently_replaced(self):
        for raw in (b"\xff", b"KEY=a\nKEY=b\n", b"missing-equals\n"):
            with self.subTest(content=raw):
                self.secrets.write_bytes(raw)
                with self.fault(409):
                    self.initialize()
                self.assertEqual(self.secrets.read_bytes(), raw)
                self.assertFalse(self.config.exists())

    def test_env_comments_blank_lines_crlf_and_escaped_quotes_survive_by_value(self):
        self.secrets.write_bytes(b'# comment\r\n\r\nexport CUSTOM="a=b \\"q\\""\r\n OTHER=\'hash#literal\'\n')
        self.initialize()
        values = bridge.parse_env_file(self.secrets)
        self.assertEqual(values["CUSTOM"], 'a=b "q"')
        self.assertEqual(values["OTHER"], "hash#literal")
        raw = self.secrets.read_bytes()
        self.edit("install", "avalon.studio")
        self.assertEqual(self.secrets.read_bytes(), raw)

    def test_last_file_write_failure_restores_preexisting_bytes_and_removes_new_files(self):
        original = b'# preserve these bytes\r\nTOKEN="synthetic value"\r\n'
        self.secrets.write_bytes(original)
        save = profiles.atomic_write_bytes

        def fail_config(path, data, **kwargs):
            if path == self.config:
                raise OSError("simulated disk failure")
            save(path, data, **kwargs)

        with patch.object(profiles, "atomic_write_bytes", side_effect=fail_config):
            with self.fault(500):
                self.initialize()
        self.assertFalse(self.config.exists())
        self.assertFalse((self.directory / "gateway-bridge.json").exists())
        self.assertEqual(self.secrets.read_bytes(), original)
        self.assertTrue(self.initialize()["created"])

    def test_destination_type_checked_before_any_replacement(self):
        self.config.mkdir()
        with patch.object(profiles, "atomic_write_bytes") as write:
            with self.fault(409):
                profiles.commit({self.secrets: b"NEW=value\n", self.config: b"{}"})
            write.assert_not_called()

    def test_manual_plugin_settings_stay_private_and_do_not_trigger_reload(self):
        self.initialize()
        original = json.loads(self.config.read_bytes())
        manual = {"type": "external", "module": "manual_fixture", "options": {"private": "opaque-setting"}}
        original["plugins"].append(manual)
        original["plugin_dir"] = "manual-directory"
        self.config.write_bytes(profiles.encode_json(original))
        with patch.object(bridge, "_probe_healthz", return_value=True), patch.object(bridge, "_gateway_request") as request:
            result = bridge.put_config(self.server, {
                "revision": profiles.revision(self.state),
                "change": {"kind": "plugin", "action": "install", "id": "rate_limit", "options": {"rpm": 13}},
            }, environ={})
            request.assert_not_called()
        self.assertFalse(result["reloaded"])
        self.assertTrue(result["reload_error"])
        self.assertNotIn("opaque-setting", json.dumps(result))
        self.assertNotIn("manual-directory", json.dumps(result))
        saved = json.loads(self.config.read_bytes())
        self.assertEqual(saved["plugins"][:-1], original["plugins"])
        self.assertEqual(saved["plugin_dir"], original["plugin_dir"])

    def test_busy_reload_keeps_saved_change_and_returns_pending_status(self):
        self.initialize()
        old = profiles.revision(self.state)
        busy = bridge._GatewayHTTPError(409, "inflight")
        with patch.object(bridge, "_probe_healthz", return_value=True), \
                patch.object(bridge, "_gateway_request", side_effect=busy):
            result = bridge.put_config(self.server, {
                "revision": old, "change": {"kind": "route", "action": "pause", "alias": "default-chat"},
            }, environ={})
        self.assertTrue(result["running"])
        self.assertFalse(result["reloaded"])
        self.assertTrue(result["reload_error"])
        self.assertNotEqual(old, result["revision"])
        saved = bridge.get_config(self.server, environ={})
        self.assertTrue(saved["routes"]["default-chat"]["paused"])
        self.assertEqual(saved["revision"], result["revision"])

    def reply(self, body):
        self.opener.open.return_value = io.BytesIO(
            body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        )

    def test_registry_only_sends_the_explicit_query_to_the_selected_host(self):
        self.initialize()
        before = profiles.revision(self.state)
        self.reply({"objects": [
            {"package": {"name": "@fixture/whale", "version": "1.9.0", "description": "小鲸\u0000",
                         "publisher": {"username": "fixture", "email": "hidden@example.invalid"},
                         "scripts": {"install": "ignored"}, "dist": {"tarball": "not-requested"}}},
            {"package": {"name": "../invalid"}}, {"package": None},
        ]})
        with patch.dict("os.environ", {"NPM_TOKEN": "synthetic-test-token", "NODE_AUTH_TOKEN": "synthetic-test-token"}):
            result = self.post("discover", {"source": "mirror", "query": " 大肥鱼 "})
        self.assertEqual(result["items"], [
            {"name": "@fixture/whale", "version": "1.9.0", "description": "小鲸", "publisher": "fixture"},
        ])
        self.opener.open.assert_called_once()
        request = self.opener.open.call_args.args[0]
        url = parse.urlsplit(request.full_url)
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "registry.npmmirror.com", "/-/v1/search"))
        self.assertEqual(parse.parse_qs(url.query), {"text": ["大肥鱼"], "size": ["12"]})
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        self.assertEqual({k.lower() for k, _ in request.header_items()}, {"accept", "accept-encoding"})
        self.assertEqual(profiles.revision(self.state), before)

    def test_non_owner_or_private_queries_never_reach_a_registry(self):
        with self.fault(403):
            self.post("discover", {"source": "npm", "query": "fixture"}, actor="backend")
        with self.fault(403):
            self.post("manifest", manifest(), actor="backend")
        for item in (
            {"query": "sk-synthetic-credential"}, {"query": "avm_" + "x" * 22},
            {"query": "a" * 48}, {"query": "http://localhost:8771/v1"},
            {"query": "owner@example.invalid"}, {"query": "127.0.0.1"}, {"query": "/private/project"},
            {"query": "fixture", "headers": {}}, {"source": "https://example.invalid", "query": "fixture"},
            {"name": "sk-fakepackagecredential", "version": "1.0.0"},
            {"name": "avk_" + "x" * 22, "version": "1.0.0"},
            {"name": "../outside", "version": "1.0.0"}, {"name": "fixture", "version": "latest"},
        ):
            with self.subTest(fields=item):
                self.reply({"objects": []})
                with self.fault(400):
                    self.post("discover", {"source": "npm"} | item)
        self.opener.open.assert_not_called()

    def test_inspection_reads_versioned_metadata_only_never_runs_or_installs_a_package(self):
        selected = {"source": "npm", "name": "@fixture/checked", "version": "1.9.0"}
        package = {"name": selected["name"], "version": selected["version"],
                   "main": "ignored.js", "scripts": {"postinstall": "ignored"},
                   "dist": {"tarball": "https://example.invalid/package.tgz"}}
        for record, code in (
            (package, 422), (package | {"name": "other"}, 502), (package | {"version": "2.0.0"}, 502),
            (package | {"avalon": manifest(version="2.0.0")}, 422),
            (package | {"avalon": manifest(scripts={})}, 400),
        ):
            with self.subTest(expected=code):
                self.reply(record)
                with self.fault(code):
                    self.post("discover", selected)
        self.opener.open.reset_mock()
        self.reply(package | {"avalon": manifest()})
        result = self.post("discover", selected)
        self.assertEqual(result, selected | {"manifest": extensions.validate_manifest(manifest())})
        self.opener.open.assert_called_once()
        request = self.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://registry.npmjs.org/@fixture%2Fchecked/1.9.0")
        self.assertFalse(self.catalog.exists())
        self.assertFalse(self.config.exists())

    def test_registry_handles_oversize_redirects_untrusted_errors_and_malformed_json(self):
        lookup = {"source": "npm", "query": "fixture"}
        for body in (b" " * (registry.MAX_BYTES + 1), b"{", b"\xff", [], {"objects": "bad"}):
            with self.subTest(kind=type(body).__name__):
                self.reply(body)
                with self.fault(502):
                    self.post("discover", lookup)
        handler = next(h for h in registry.request.build_opener.call_args.args if isinstance(h, registry._NoRedirect))
        with self.fault(502):
            handler.redirect_request(None, None, 302, "", {}, "https://example.invalid")
        for failure in (
            TimeoutError("sensitive details"),
            error.HTTPError("https://example.invalid", 403, "sensitive details", {}, io.BytesIO(b"sensitive details")),
        ):
            self.opener.open.side_effect = failure
            with self.assertRaises(Fault) as caught:
                self.post("discover", lookup)
            self.assertEqual(caught.exception.status, 502)
            self.assertNotIn("sensitive details", str(caught.exception))
