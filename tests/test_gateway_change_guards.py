"""Synthetic checks for gateway route dependencies, credentials and legacy profiles."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from desk import gateway_bridge as bridge
from desk.gateway_changes import apply_change, contains_credential
from desk.store import Fault


def upstream(**updates):
    return {
        "name": "sample", "model": "test-model", "provider": "example",
        "base_url": "https://example.invalid/v1", "protocols": ["chat"],
        "api_key": "fixture-new-value", **updates,
    }


def create(*nodes, alias="new", **settings):
    return {"kind": "route", "action": "create", "alias": alias,
            "route": {"upstreams": list(nodes), **settings}}


REMOVE = {"kind": "route", "action": "delete", "alias": "target"}


class GatewayChangeGuardTests(unittest.TestCase):
    def setUp(self):
        self.master = "fixture-master-0123456789"
        self.values = {"OTHER_TOKEN": "fixture-other-token"}
        self.env = {"MANUAL": "fixture-manual-value"}
        node = {"model": "old", "base_url": "https://test.invalid/v1",
                "api_key_env": "MANUAL", "protocols": ["chat"]}
        self.cfg = {"models": {"source": {"upstreams": [node.copy()]}, "target": node}}

    def apply(self, change):
        apply_change(change, cfg=self.cfg, secrets_env=self.values,
                     environ=self.env | self.values, master_key=self.master)

    def reject(self, change, *, status=400, secret=None):
        before = deepcopy((self.cfg, self.values))
        with self.assertRaises(Fault) as err:
            self.apply(change)
        self.assertEqual(err.exception.status, status)
        self.assertEqual((self.cfg, self.values), before)
        if secret:
            self.assertNotIn(secret, str(err.exception))
            self.assertIn("凭据", str(err.exception))

    def test_global_and_other_pool_destinations_must_be_reassigned_before_delete(self):
        self.cfg["routing_rules"] = [{"when": {"has_images": True}, "to": "target"}]
        self.reject(REMOVE, status=409)
        self.cfg["routing_rules"] = []
        self.cfg["models"]["source"]["rules"] = [{"action": "pause", "to": "target"}]
        self.reject(REMOVE, status=409)
        self.cfg["models"]["source"]["rules"] = [{"to": "source"}]
        self.apply(REMOVE)
        self.assertNotIn("target", self.cfg["models"])

    def test_source_predicates_and_rules_deleted_with_their_pool_are_not_references(self):
        self.cfg["models"]["target"]["rules"] = [{"to": "target"}]
        self.cfg["routing_rules"] = [
            {"alias": "target", "to": "source"},
            {"when": {"model": "target"}, "prefer_upstream": "target"},
        ]
        self.cfg["plugins"] = [
            {"type": "header_inject", "headers": {"X-Title": "All"}, "aliases": []},
            {"type": "model_rewrite", "rules": [{"match": "target", "to": "source"}]},
        ]
        rules = deepcopy(self.cfg["routing_rules"])
        self.apply(REMOVE)
        self.assertEqual(self.cfg["routing_rules"], rules)

    def test_scoped_header_is_never_silently_widened(self):
        entry = {"type": "header_inject", "headers": {"X-Project": "Example"}}
        for scope in (["target"], ["source", "target"]):
            self.cfg["plugins"] = [entry | {"aliases": scope}]
            self.reject(REMOVE, status=409)
        self.cfg["plugins"][0]["enabled"] = False
        self.apply(REMOVE)
        self.assertEqual(self.cfg["plugins"][0]["aliases"], ["source", "target"])
        self.reject({"kind": "plugin", "action": "enable", "id": "header_inject"})

    def test_all_nodes_and_pool_metadata_checked_before_mutation(self):
        later = "fixture-later-value"
        for secret in (self.master, self.env["MANUAL"], self.values["OTHER_TOKEN"],
                       "fixture-new-value", later, "sk-" + "example" * 4):
            for field in ("name", "model", "provider", "base_url", "alias", "rules"):
                with self.subTest(field=field):
                    node = upstream()
                    extra = {}
                    if field == "rules":
                        extra["rules"] = [{"name": secret, "to": "source"}]
                    elif field == "alias":
                        extra["alias"] = secret
                    elif field == "base_url":
                        node[field] = f"https://example.invalid/{secret}/v1"
                    else:
                        node[field] = "label-" + secret
                    self.reject(create(node, upstream(api_key=f" {later} "), **extra), secret=secret)

    def test_resolved_model_and_plugin_map_keys_are_also_public(self):
        self.reject(create(upstream(provider=self.env["MANUAL"].upper())), secret=self.env["MANUAL"])
        old = self.cfg["models"]["target"]
        old.pop("model")
        old["model_env"] = "MANUAL"
        self.reject({"kind": "route", "action": "update", "alias": "target",
                     "route": {"upstreams": [{"source_index": 0, "name": "renamed"}]}},
                    secret=self.env["MANUAL"])
        self.reject({"kind": "plugin", "action": "install", "id": "agent_budget",
                     "options": {"per_agent_rpm": {self.master: 12}}}, secret=self.master)

    def test_editing_legacy_privacy_off_requires_explicit_activation(self):
        change = {"kind": "plugin", "id": "privacy_guard"}
        for flags in ({}, {"enabled": True}, {"enabled": False}):
            with self.subTest(flags=flags):
                old = {"type": "privacy_guard", "mode": "off", "fail_mode": "closed", **flags}
                self.cfg["plugins"] = [old]
                self.apply(change | {"action": "configure", "options": {"mode": "redact"}})
                self.assertEqual(self.cfg["plugins"], [old | {"mode": "redact", "enabled": False}])
                self.apply(change | {"action": "enable"})
                self.assertEqual(self.cfg["plugins"], [old | {"mode": "redact", "enabled": True}])

    def test_read_only_classifier_recognizes_nested_and_encoded_values(self):
        for value in ({"nested": [{"model": "Bearer synthetic-credential"}]},
                      {"base_url": "https://example.invalid/fixture%2Dmanual%2Dvalue"},
                      {"headers": {self.env["MANUAL"]: "ordinary"}},
                      ["avk_" + "a" * 36], "AIza" + "A" * 35,
                      "https://username:password@example.invalid/v1"):
            self.assertTrue(contains_credential(value, self.env.values()))
        self.assertFalse(contains_credential({"provider": "local", "model": "test-model"}, ["local", "test"]))
        self.assertFalse(contains_credential({"base_url": "https://example.invalid/v1"}, [None, ""]))
        self.apply(create(upstream(api_key="test", name="test-local", base_url="http://127.0.0.1:8080/v1")))
        self.assertIn("new", self.cfg["models"])


class LegacyGatewayBindingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.server = SimpleNamespace(state=Path(temporary.name))
        self.directory = self.server.state / "model-profiles"
        self.directory.mkdir()
        self.secrets = self.directory / "secrets.env"
        self.legacy = self.directory / "gateway.env"
        self.config = self.directory / "gateway.json"
        self.live = self.enterContext(patch.object(bridge, "_probe_healthz", return_value=False))
        self.request = self.enterContext(patch.object(bridge, "_gateway_request", return_value={}))
        self.key = "synthetic-managed-master-001"
        self.values = {"RELAYDESK_MODEL_KEY": self.key, "TEAM_KEY": "synthetic-shared-key",
                       "TEAM_URL": "https://team.invalid/v1"}
        self.node = {"model": "demo", "protocols": ["chat"], "api_key_env": "TEAM_KEY", "base_url_env": "TEAM_URL"}
        self.routes = {"a": self.node.copy(), "b": {"upstreams": [self.node.copy()]}}
        self.config.write_text(json.dumps({"models": self.routes}), encoding="utf-8")
        bridge._write_secrets_env(self.secrets, self.values)

    def test_file_master_wins_over_stale_process_key_and_keeps_fallbacks(self):
        process_key = "synthetic-process-master-002"
        legacy_key = "synthetic-legacy-master-003"
        bridge._write_secrets_env(self.legacy, {"RELAYDESK_MODEL_KEY": legacy_key})
        env = {"RELAYDESK_MODEL_KEY": process_key}
        self.live.return_value = True
        bridge.get_status(self.server, environ=env)
        self.assertEqual(self.request.call_args.args[1], self.key)
        replacement = "synthetic-rotated-master-004"
        result = bridge.put_config(self.server, {"secrets": {"RELAYDESK_MODEL_KEY": replacement}}, environ=env)
        self.assertTrue(result["reloaded"])
        self.assertEqual(self.request.call_args.args[1], self.key)
        bridge.get_status(self.server, environ=env)
        self.assertEqual(self.request.call_args.args[1], replacement)
        self.assertNotIn(replacement, json.dumps(result))
        bridge._write_secrets_env(self.secrets, {"TEAM_KEY": self.values["TEAM_KEY"]})
        self.assertEqual(bridge.gateway_settings_full(self.server.state, env)[2], process_key)
        self.assertEqual(bridge.gateway_settings_full(self.server.state, {})[2], legacy_key)

    def test_legacy_one_node_edit_splits_shared_bindings_in_both_orders(self):
        new_key = "synthetic-isolated-key"
        new_base = "https://new.invalid/v1"
        for reverse in (False, True):
            for explicit in (False, True):
                with self.subTest(reverse=reverse, explicit=explicit):
                    self.config.write_text(json.dumps({"models": self.routes}), encoding="utf-8")
                    bridge._write_secrets_env(self.secrets, self.values)
                    edit = self.node | {"api_key": new_key, "base_url": new_base}
                    if not explicit:
                        del edit["base_url_env"], edit["api_key_env"]
                    routes = {"a": edit, "b": self.routes["b"]}
                    if reverse:
                        routes = dict(reversed(routes.items()))
                    public = bridge.put_config(self.server, {"models": routes}, environ={})
                    saved = json.loads(self.config.read_bytes())["models"]
                    values = bridge.parse_env_file(self.secrets)
                    changed, untouched = (saved[alias]["upstreams"][0] for alias in ("a", "b"))
                    for field, value in (("api_key_env", new_key), ("base_url_env", new_base)):
                        original = self.node[field]
                        self.assertEqual(untouched[field], original)
                        self.assertEqual(values[original], self.values[original])
                        self.assertNotEqual(changed[field], original)
                        self.assertEqual(values[changed[field]], value)
                    self.assertNotIn(new_key, json.dumps(public))
                    self.assertNotIn(self.values["TEAM_KEY"], json.dumps(public))

    def test_unchanged_manual_bindings_are_not_copied_into_managed_secrets(self):
        bridge._write_secrets_env(self.secrets, {"RELAYDESK_MODEL_KEY": self.key})
        bridge._write_secrets_env(self.legacy, {"TEAM_URL": self.values["TEAM_URL"] + "/"})
        env = {"TEAM_KEY": self.values["TEAM_KEY"]}
        edit = self.node | {"base_url": self.values["TEAM_URL"], "api_key": self.values["TEAM_KEY"]}
        bridge.put_config(self.server, {"routes": self.routes | {"a": edit}}, environ=env)
        values = bridge.parse_env_file(self.secrets)
        self.assertNotIn("TEAM_URL", values)
        self.assertNotIn("TEAM_KEY", values)
        node = json.loads(self.config.read_bytes())["models"]["a"]["upstreams"][0]
        self.assertEqual(node["api_key_env"], "TEAM_KEY")
        self.assertEqual(node["base_url_env"], "TEAM_URL")

    def test_split_bindings_reserve_legacy_and_environment_names(self):
        bridge._write_secrets_env(self.legacy, {"AVALON_RT_A_0_BASE": "https://manual.invalid/v1"})
        env = {"AVALON_RT_A_0_KEY": "reserved-synthetic-value"}
        edit = self.node | {"api_key": "new-synthetic-value", "base_url": "https://new.invalid/v1"}
        bridge.put_config(self.server, {"routes": self.routes | {"a": edit}}, environ=env)
        values = bridge.parse_env_file(self.secrets)
        self.assertNotIn("AVALON_RT_A_0_BASE", values)
        self.assertNotIn("AVALON_RT_A_0_KEY", values)
        changed = json.loads(self.config.read_bytes())["models"]["a"]["upstreams"][0]
        self.assertEqual(values[changed["api_key_env"]], edit["api_key"])
        self.assertEqual(values[changed["base_url_env"]], edit["base_url"])

    def test_conflicting_values_for_a_new_shared_variable_are_rejected_atomically(self):
        initial = self.config.read_bytes(), self.secrets.read_bytes()
        routes = {alias: self.node | {"api_key_env": "NEW_KEY", "api_key": "new-synthetic-" + alias}
                  for alias in ("a", "b")}
        with self.assertRaises(Fault) as caught:
            bridge.put_config(self.server, {"routes": routes}, environ={})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual((self.config.read_bytes(), self.secrets.read_bytes()), initial)

    def test_display_masks_cannot_be_written_back_as_credentials_or_addresses(self):
        initial = self.config.read_bytes(), self.secrets.read_bytes()
        for data in ({"secrets": {"TEAM_KEY": "[REDACTED]"}},
                     {"routes": {"a": self.node | {"api_key": "syn••••key"}}},
                     {"routes": {"a": self.node | {"base_url": "https://team.invalid/[REDACTED]",
                                                   "api_key": "new-synthetic-value"}}}):
            with self.subTest(fields=list(data)), self.assertRaises(Fault):
                bridge.put_config(self.server, data, environ={})
            self.assertEqual((self.config.read_bytes(), self.secrets.read_bytes()), initial)
