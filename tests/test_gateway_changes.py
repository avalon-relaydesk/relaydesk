"""Synthetic owner operations only. No profile files, model workers or requests."""
import copy
import json
import unittest

from desk.gateway_changes import apply_change, plugin_is_managed
from desk.model_plugins import PluginContext, PluginError, load_plugins
from desk.store import Fault


def upstream(**kwargs):
    return {
        "name": "sample", "model": "model-a", "base_url": "https://example.invalid/v1",
        "protocols": ["chat"], "api_key": "synthetic-provider", **kwargs,
    }


def route(action, alias="owner", *nodes, **options):
    change = {"kind": "route", "action": action, "alias": alias}
    if nodes or options:
        change["route"] = {"upstreams": list(nodes), **options}
    return change


def plugin(action, kind, **options):
    change = {"kind": "plugin", "action": action, "id": kind}
    if action in {"configure", "install"}:
        change["options"] = options
    return change


class GatewayChangesTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "models": {"owner": {
                "base_url_env": "OWNER_BASE", "model_env": "OWNER_MODEL", "api_key_env": "OWNER_KEY",
                "protocols": ["responses"], "name": "legacy", "context_window": 32000,
            }},
            "plugins": [{"type": "usage_metrics"}, {"type": "audit_log", "path": "local.jsonl"}],
            "keys_path": "custom-keys.json", "routing_rules": [], "auto_pools": False,
        }
        self.env = {
            "OWNER_BASE": "https://owner.invalid/v1", "OWNER_KEY": "synthetic-previous",
            "RELAYDESK_MODEL_KEY": "synthetic-inbound-key-for-tests",
        }

    def change(self, change):
        apply_change(change, cfg=self.cfg, secrets_env=self.env,
                     environ={"OWNER_MODEL": "private-name", **self.env},
                     master_key=self.env["RELAYDESK_MODEL_KEY"])

    def reject(self, change, status=None):
        before = copy.deepcopy((self.cfg, self.env))
        with self.assertRaises(Fault) as caught:
            self.change(change)
        if status:
            self.assertEqual(caught.exception.status, status)
        self.assertEqual(before, (self.cfg, self.env))
        for secret in ("synthetic-previous", "synthetic-provider", self.env["RELAYDESK_MODEL_KEY"]):
            self.assertNotIn(secret, str(caught.exception))

    def nodes(self, alias):
        return self.cfg["models"][alias]["upstreams"]

    def test_named_groups_reference_routes_without_copying_any_provider_secret(self):
        self.change(route("create", "second", upstream()))
        baseline = copy.deepcopy((self.cfg, self.env))
        key = "group/daily"
        target = {"kind": "group", "alias": key}
        spec = {"members": ["owner", "second"], "strategy": "order"}
        self.change(dict(target, action="create", group=spec))
        self.assertEqual(self.cfg["route_groups"][key], dict(spec, paused=False))
        self.assertEqual(baseline, ({k: v for k, v in self.cfg.items() if k != "route_groups"}, self.env))
        self.change(dict(target, action="pause"))
        self.reject(route("delete", "second"), 409)
        self.reject(route("create", key, upstream()), 409)
        self.change(dict(target, action="update", group={"members": ["second", "owner"], "strategy": "rotate"}))
        self.assertTrue(self.cfg["route_groups"][key]["paused"])
        self.reject(route("update", "second", {"source_index": 0}, stays="strict"), 409)
        self.change(dict(target, action="resume"))
        self.assertFalse(self.cfg["route_groups"][key]["paused"])
        self.change(dict(target, action="delete"))
        self.assertEqual(baseline, (self.cfg, self.env))
        self.change(route("delete", "second"))

    def test_invalid_group_drafts_and_external_profiles_are_never_written(self):
        self.change(route("create", "second", upstream()))
        spec = {"members": ["owner", "second"], "strategy": "order"}
        create = {"kind": "group", "alias": "group/daily", "action": "create", "group": spec}
        for alias in ("group/", "group/.", "group/nested/name", "group/" + "a" * 65,
                      "group/synthetic-previous", "auto/group", None):
            self.reject(dict(create, alias=alias), 400)
        for extra in ({"strategy": "arbitrary"}, {"members": ["owner", "absent"]},
                      {"members": ["owner"]}, {"members": ["owner", "owner"]},
                      {"members": ["group/daily", "second"]}, {"members": ["owner", "auto/second"]},
                      {"members": ["owner", None]}, {"paused": False}, {"api_key": "synthetic-provider"}):
            self.reject(dict(create, group=spec | extra), 400)
        self.reject(dict(create, extra="no"), 400)
        self.reject(dict(create, action="update"), 404)
        for k, v in (("enabled_models_env", "ACTIVE_MODELS"), ("secrets_env", "manual.env")):
            self.cfg[k] = v
            self.reject(create, 409)
            self.cfg.pop(k)
        self.change(route("create", "group/daily", upstream()))
        self.reject(create, 409)

    def test_create_stores_only_references_and_removes_only_owned_variables(self):
        baseline = copy.deepcopy((self.cfg, self.env))
        for alias in ("a-b", "a.b"):
            self.change(route("create", alias, upstream(api_key="synthetic-" + alias)))
        first, second = (self.nodes(a)[0] for a in ("a-b", "a.b"))
        for field in ("api_key_env", "base_url_env"):
            self.assertNotEqual(first[field], second[field])
        self.assertEqual(self.env[first["api_key_env"]], "synthetic-a-b")
        self.assertEqual(self.env[second["api_key_env"]], "synthetic-a.b")
        self.assertNotIn("synthetic-", json.dumps(self.cfg))
        self.change(route("delete", "a.b"))
        self.assertIn(first["api_key_env"], self.env)
        self.assertNotIn(second["api_key_env"], self.env)
        self.change(route("delete", "a-b"))
        self.assertEqual((self.cfg, self.env), baseline)

    def test_changes_to_simple_route_preserve_existing_manual_bindings(self):
        original_env = dict(self.env)
        self.change(route("update", "owner", {
            "source_index": 0, "name": "renamed", "api_key": "  ", "model": "private-name",
            "base_url": self.env["OWNER_BASE"] + "/",
        }))
        updated = self.cfg["models"]["owner"]
        self.assertEqual(updated["name"], "renamed")
        self.assertEqual(updated["context_window"], 32000)
        self.assertEqual(updated["model_env"], "OWNER_MODEL")
        self.assertEqual(updated["api_key_env"], "OWNER_KEY")
        self.assertEqual(updated["base_url_env"], "OWNER_BASE")
        self.assertEqual(self.env, original_env)
        self.change(route("pause"))
        self.assertTrue(self.cfg["models"]["owner"]["paused"])
        self.change(route("resume"))
        self.assertFalse(self.cfg["models"]["owner"]["paused"])
        self.change(route("update", "owner", {"source_index": 0, "model": "replacement"}))
        self.assertEqual(self.cfg["models"]["owner"]["model"], "replacement")
        self.assertNotIn("model_env", self.cfg["models"]["owner"])
        self.assertNotIn("OWNER_MODEL", self.env)

    def test_inline_local_url_and_new_local_nodes_never_inherit_keys(self):
        local = "http://127.0.0.1:11434/v1"
        self.cfg["models"]["old"] = {"base_url": local, "model": "sample", "protocols": ["chat"]}
        self.env["AVALON_RT_OLD_0_KEY"] = "unused-legacy-secret"
        before = dict(self.env)
        self.change(route("update", "old", {"source_index": 0, "context_window": 8192}))
        self.assertEqual(self.env, before)
        self.assertEqual(self.cfg["models"]["old"]["base_url"], local)
        self.assertNotIn("api_key_env", self.cfg["models"]["old"])
        self.change(route("update", "owner", upstream(base_url=local, api_key="")))
        self.assertNotIn("api_key_env", self.cfg["models"]["owner"])
        self.assertEqual(self.env["OWNER_KEY"], before["OWNER_KEY"])

    def test_changing_destination_requires_a_different_key_or_explicit_local_clear(self):
        remote = {"source_index": 0, "base_url": "https://fresh.invalid/v2"}
        for override in ({}, {"api_key": "synthetic-previous"}, {"clear_api_key": True},
                         {"api_key": self.env["RELAYDESK_MODEL_KEY"]}):
            self.reject(route("update", "owner", remote | override))
        self.change(route("update", "owner", remote | {"api_key": "synthetic-new"}))
        node = self.cfg["models"]["owner"]
        self.assertEqual(self.env["OWNER_KEY"], "synthetic-previous")
        self.assertEqual(self.env[node["api_key_env"]], "synthetic-new")
        local = {"source_index": 0, "base_url": "http://localhost:8000/v1"}
        self.reject(route("update", "owner", local))
        self.change(route("update", "owner", local | {"clear_api_key": True}))
        self.assertNotIn("api_key_env", self.cfg["models"]["owner"])
        self.assertNotIn("synthetic-new", self.env.values())

    def test_update_reordering_shared_reference_and_unrelated_fields(self):
        self.change(route("create", "pool", upstream(), upstream(name="b", api_key="second"),
                          strategy="order", paused=True, cooldown_seconds=3))
        a, b = self.nodes("pool")
        self.cfg["models"]["shared"] = dict(a)
        self.change(route("update", "pool", {"source_index": 1, "name": "new-first"},
                          {"source_index": 0, "name": "new-second", "api_key": "replacement"}))
        fresh_b, fresh_a = self.nodes("pool")
        self.assertEqual(fresh_b["api_key_env"], b["api_key_env"])
        self.assertNotEqual(fresh_a["api_key_env"], a["api_key_env"])
        self.assertEqual(self.env[a["api_key_env"]], "synthetic-provider")
        self.assertTrue(self.cfg["models"]["pool"]["paused"])
        self.assertEqual(self.cfg["models"]["pool"]["cooldown_seconds"], 3)
        self.change(route("delete", "pool"))
        self.assertIn(a["api_key_env"], self.env)
        self.assertNotIn(b["api_key_env"], self.env)

    def test_malformed_untrusted_route_edits_are_atomic(self):
        self.reject(route("create", "owner", upstream()), 409)
        self.reject(route("delete"), 409)
        self.reject(route("update", "missing", upstream()), 404)
        self.reject(route("create", "auto/a", upstream()))
        self.reject(route("update", "owner", {"source_index": 0}, {"source_index": 0}))
        self.reject(route("update", "owner", {"source_index": True}))
        self.reject(route("update", "owner", {"source_index": -1}))
        self.reject(route("update", "owner", {"source_index": 1}))
        self.reject(route("create", "new", upstream(), plugin_dir="bad"))
        self.reject(route("create", "new", upstream(), strategy=[]))
        self.reject(route("pause") | {"secrets": {}})
        for params in (
            {"api_key_env": "OWNER_KEY"}, {"model_env": "OWNER_MODEL"}, {"base_url_env": "OWNER_BASE"},
            {"source_index": 0}, {"api_key": ""}, {"api_key": True}, {"clear_api_key": True},
            {"api_key": self.env["RELAYDESK_MODEL_KEY"]}, {"api_key": "test\nsecret"},
            {"base_url": "https://foo:bar@example.invalid/v1"}, {"base_url": "http://example.invalid"},
            {"base_url": "https://example.invalid/?a=1"}, {"base_url": "http://192.168.2.2"},
            {"base_url": "http:///missing"}, {"protocols": ["fake"]}, {"protocols": []},
            {"model": ""}, {"weight": float("nan")}, {"weight": float("inf")}, {"context_window": -1},
        ):
            with self.subTest(fields=list(params)):
                self.reject(route("create", "new", upstream(), upstream(**params)))
        self.cfg["allow_private_network"] = True
        self.change(route("create", "new", upstream(base_url="http://192.168.2.2", api_key="")))
        self.assertNotIn("api_key_env", self.nodes("new")[0])

    def test_custom_profiles_and_corruption_are_not_overwritten(self):
        for field in ("secrets_env", "enabled_models_env"):
            self.cfg[field] = "CUSTOM"
            self.reject(route("pause"), 409)
            self.cfg.pop(field)
        for path in ("secrets.env", "./secrets.env"):
            self.cfg["secrets_env"] = path
            self.change(route("pause"))
            self.assertEqual(self.cfg["secrets_env"], path)
        self.cfg["models"]["broken"] = {"upstreams": []}
        self.reject(route("create", "x", upstream()))
        self.reject(plugin("install", "rate_limit", rpm=1))
        self.cfg["models"] = {}
        self.reject(route("create", "x", upstream()))

    def test_partial_edit_preserves_legacy_fields_and_manual_plugin_references(self):
        node = self.cfg["models"]["owner"]
        node.pop("name")
        node["provider"] = "Legacy-Case"
        before = copy.deepcopy(node)
        self.change(route("update", "owner", {"source_index": 0, "context_window": 64000}))
        self.assertEqual(self.cfg["models"]["owner"], before | {"context_window": 64000})
        self.change(route("create", "extra", upstream()))
        generated = self.nodes("extra")[0]["api_key_env"]
        self.cfg["plugins"].append({"type": "external", "module": "local", "options": {"variable": generated}})
        self.change(route("delete", "extra"))
        self.assertIn(generated, self.env)

    def test_header_credentials_from_custom_environment_names_are_rejected(self):
        self.cfg["models"]["owner"]["api_key_env"] = "AUTH_CUSTOM"
        self.env["AUTH_CUSTOM"] = "opaque-example"
        self.reject(plugin("install", "header_inject", headers={"X-Title": "label opaque-example"}))
        self.cfg["models"]["owner"]["api_key_env"] = "OWNER_MODEL"
        self.reject(plugin("install", "header_inject", headers={"X-Project": "private-name"}))

    def test_old_off_mode_restores_intentionally_without_changing_private_options(self):
        old = {"type": "privacy_guard", "mode": "off", "allowlist": ["  literal  "], "fail_mode": "closed"}
        self.cfg["plugins"].append(old)
        self.change(plugin("configure", "privacy_guard", enabled=False))
        self.assertEqual(self.cfg["plugins"][-1], old | {"enabled": False})
        self.change(plugin("configure", "privacy_guard", mode="block", enabled=True))
        self.assertEqual(self.cfg["plugins"][-1], old | {"enabled": True, "mode": "block"})

    def test_invalid_types_are_client_errors_without_partial_mutation(self):
        for invalid in (None, [], {}, {"kind": "route", "action": {}},
                        {"kind": "plugin", "action": "disable", "id": []},
                        {"kind": "plugin", "action": "install", "id": "privacy_guard", "options": []},
                        route("update", "owner", {"source_index": 0, "model": []}),
                        route("update", "owner", {"source_index": 0, "base_url": {}}),
                        route("update", "owner", {"source_index": 0, "clear_api_key": 1}),
                        route("update", "owner", {"source_index": 0, "name": "\ud800"})):
            self.reject(invalid, 400)

    def test_rate_limit_install_configure_disable_enable_and_remove(self):
        original = copy.deepcopy(self.cfg)
        self.change(plugin("install", "rate_limit", rpm=1, per_alias={"owner": 1}))
        self.reject(plugin("install", "rate_limit", rpm=2), 409)
        self.change(plugin("configure", "rate_limit", rpm=2))
        self.assertEqual(self.cfg["plugins"][-1]["per_alias"], {"owner": 1})
        loaded = load_plugins(self.cfg["plugins"][-1:])
        for i in range(2):
            ctx = PluginContext("chat", "owner", alias="owner")
            if i:
                with self.assertRaises(PluginError) as caught:
                    loaded[0].before_upstream(ctx, {}, {})
                self.assertEqual(caught.exception.status, 429)
            else:
                loaded[0].before_upstream(ctx, {}, {})
        self.change(plugin("disable", "rate_limit"))
        self.assertEqual(load_plugins(self.cfg["plugins"][-1:]), [])
        self.change(plugin("enable", "rate_limit"))
        self.assertEqual(len(load_plugins(self.cfg["plugins"][-1:])), 1)
        self.change(plugin("uninstall", "rate_limit"))
        self.assertEqual(original, self.cfg)

    def test_configure_preserves_plugin_order_off_state_and_unrelated_settings(self):
        privacy = {"type": "privacy_guard", "mode": "mask", "denylist": ["private-word"]}
        self.cfg["plugins"].insert(1, privacy)
        self.change(plugin("configure", "privacy_guard", enabled=False, fail_mode="closed"))
        self.assertEqual(self.cfg["plugins"][1], privacy | {"enabled": False, "fail_mode": "closed"})
        self.change(plugin("configure", "privacy_guard", enabled=True, mode="redact"))
        self.assertEqual(self.cfg["plugins"][1]["denylist"], ["private-word"])
        self.cfg["plugins"][1]["mode"] = "off"
        self.change(plugin("enable", "privacy_guard"))
        self.assertEqual(self.cfg["plugins"][1]["mode"], "mask")
        self.change(plugin("install", "agent_budget", default_daily_tokens=500))
        self.change(plugin("install", "header_inject", headers={"X-Title": "Avalon"}, aliases=["owner"]))
        self.change(plugin("install", "model_rewrite", rules=[{"match": "code-*", "to": "owner"}]))
        self.assertTrue(all(plugin_is_managed(p) for p in self.cfg["plugins"][3:]))
        self.change(route("create", "spare", upstream()))
        self.reject(route("delete", "owner"), 409)
        self.change(plugin("uninstall", "model_rewrite"))
        self.reject(route("delete", "owner"), 409)
        self.change(plugin("uninstall", "header_inject"))
        self.change(route("delete", "owner"))

    def test_protected_invalid_or_ambiguous_plugins_are_read_only(self):
        for item in (
            "rate_limit", {"type": "usage_metrics"}, {"type": "audit_log"},
            {"type": "external", "module": "manual"}, {"type": "privacy_guard", "hmac_seed": "manual"},
            {"type": "agent_budget", "revocation_dir": "manual"}, {"type": "header_inject", "headers": {}},
            {"type": "rate_limit", "name": "privacy_guard", "rpm": 1}, {"type": ["bad"]},
        ):
            self.assertFalse(plugin_is_managed(item))
        for kind in ("usage_metrics", "audit_log", "external", "unknown"):
            self.reject(plugin("uninstall", kind))
        self.cfg["plugins"].append({"type": "privacy_guard", "mode": "mask", "hmac_seed": "manual"})
        self.reject(plugin("configure", "privacy_guard", mode="block"), 409)
        self.cfg["plugins"].extend(["rate_limit", {"type": "rate_limit", "rpm": 1}])
        self.reject(plugin("disable", "rate_limit"), 409)

    def test_plugin_options_must_be_effective_and_cannot_inject_code_or_credentials(self):
        for kind, options in (
            ("rate_limit", {}), ("rate_limit", {"rpm": True}), ("rate_limit", {"type": "usage_metrics"}),
            ("agent_budget", {"enabled": True}), ("agent_budget", {"per_agent_rpm": {}}),
            ("privacy_guard", {"mode": "off"}), ("privacy_guard", {"mode": "mask", "command": "not-allowed"}),
            ("privacy_guard", {"mode": "mask", "l2_backend": "pf_serve"}),
            ("privacy_guard", {"mode": "mask", "l2_backend": "onnx", "l2_model_id": ".."}),
            ("model_rewrite", {"rules": [{"match": "test", "to": "missing"}]}),
            ("header_inject", {"headers": {"Authorization": "value"}}),
            ("header_inject", {"headers": {"X-Session-Token": "value"}}),
            ("header_inject", {"headers": {"X-Title": "synthetic-previous"}}),
            ("header_inject", {"headers": {"X-Title": "sk-example"}}),
            ("header_inject", {"headers": {"X-Title": "label\r\nX-Other: value"}}),
            ("header_inject", {"headers": {"X-Title": "label"}, "aliases": ["missing"]}),
        ):
            with self.subTest(kind=kind, fields=list(options)):
                self.reject(plugin("install", kind, **options))
