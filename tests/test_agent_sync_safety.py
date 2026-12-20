"""Safety properties for legacy Agent clients and external MCP integration."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from desk import agent_adapters as agents
from desk.store import Fault


class AgentSyncSafetyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        env = patch.dict(os.environ, {k: str(self.home) for k in ("APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE")} |
                         {"CODEX_HOME": ""})
        env.start()
        self.addCleanup(env.stop)
        self.server = SimpleNamespace(worker_only=False, store=SimpleNamespace(owner_id="owner"),
                                      mcp_http_port=19229, state=self.home / ".relay")

    def sync(self, client, mode="mcp", apply=False, **opts):
        return agents.sync_agent(client, mode=mode, dry_run=not apply, home=self.home, **opts)

    def test_managed_preview_hides_unrelated_json_and_refuses_stale_and_changed_settings(self):
        path = self.home / ".cursor/mcp.json"
        path.parent.mkdir()
        private = {"mcpServers": {"other-app": {"headers": {"Authorization": "Bearer NO-EXPORT"}}},
                   "other": "some-app-directory"}
        path.write_text(json.dumps(private))
        result = self.sync("cursor")
        self.assertEqual(json.loads(result["diff"])["mcpServers"]["avalon-cursor"]["url"], agents.DEFAULT_MCP_URL)
        for secret in ("other-app", "NO-EXPORT", "some-app-directory", str(self.home)):
            self.assertNotIn(secret, json.dumps(result))
        revision = result["config_revision"]
        for opts in ({"mcp_url": "http://127.0.0.1:19229/mcp"}, {"mode": "both"}):
            with self.assertRaises(Fault) as error:
                self.sync("cursor", apply=True, expected_revision=revision, **opts)
            self.assertEqual(error.exception.status, 409)
        private["recent"] = True
        path.write_text(json.dumps(private))
        with self.assertRaises(Fault) as error:
            self.sync("cursor", apply=True, expected_revision=revision)
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(json.loads(path.read_bytes()), private)
        result = self.sync("cursor", apply=True, expected_revision=self.sync("cursor")["config_revision"])
        self.assertTrue(result["applied"])
        written = json.loads(path.read_bytes())
        del written["mcpServers"]["avalon-cursor"]
        self.assertEqual(written, private)
        self.assertFalse(self.sync("cursor")["changed"])

    def test_preview_does_not_return_toml_or_touch_existing_keys(self):
        path = self.home / ".codex" / "config.toml"
        path.parent.mkdir()
        text = 'model = "other"\n[mcp_servers.elsewhere]\ncommand = "hidden-command"\n'
        path.write_text(text, encoding="utf-8")
        preview = self.sync("codex", "both")
        self.assertNotIn("hidden-command", json.dumps(preview))
        self.assertIn("relaydesk", preview["diff"])
        with self.assertRaises(Fault):
            self.sync("codex", "both", True, expected_revision=preview["config_revision"], alias="different")
        self.assertEqual(path.read_text(), text)

    def test_existing_yaml_blocks_survive_both_directions_of_partial_update(self):
        for client, rel in [("hermes", ".hermes/config.yaml"), ("goose", ".config/goose/config.yaml")]:
            with self.subTest(client=client):
                path = self.home / rel
                path.parent.mkdir(parents=True)
                path.write_text("# Settings\nuser_field: original\n")
                self.sync(client, "both", True, alias="first", gateway_port=19231)
                self.sync(client, "mcp", True, mcp_url="http://127.0.0.1:19229/mcp")
                value = path.read_text()
                for part in ("first", "19231", "user_field: original", "19229/mcp"):
                    self.assertIn(part, value)
                preview = self.sync(client, "gateway", alias="second")
                self.assertNotIn("19229/mcp", preview["diff"])
                self.sync(client, "gateway", True, alias="second", expected_revision=preview["config_revision"])
                value = path.read_text()
                self.assertIn("second", value)
                self.assertIn("19229/mcp", value)
                self.assertNotIn("first", value)
                self.assertEqual(value.count(agents.SYNC_BEGIN), 1)
                self.assertFalse(self.sync(client, "gateway", alias="second")["changed"])

    def test_ambiguous_json_yaml_and_extra_markers_cannot_be_overwritten(self):
        for client, values in (
                ("cursor", ['{"mcpServers":[]}', '{"a":1,"a":2}', '{"other":NaN}']),
                ("hermes", [agents.SYNC_BEGIN, agents.SYNC_END,
                            "mcp_servers:\n  personal:\n    enabled: true",
                            agents.SYNC_BEGIN + "\nunique: keep\n" + agents.SYNC_END])):
            path = self.home / agents.AGENT_MAP[client]["config_rel"]
            path.parent.mkdir(parents=True)
            for content in values:
                path.write_text(content)
                with self.assertRaises(ValueError):
                    self.sync(client, apply=True)
                self.assertEqual(path.read_text(), content)

    def test_http_binds_actor_token_to_current_service_and_requires_preview_for_writes(self):
        listing, write = "/api/agents", "/api/agents/sync"
        args = {"agent_id": "codex", "mode": "mcp"}
        url = "http://127.0.0.1:19229/mcp"
        for foreign in ("https://example.invalid/mcp", url + "?secret=x", "http://127.0.0.1:8081/mcp"):
            with self.assertRaises(Fault) as error:
                agents.handle(self.server, "owner", "GET", listing, {}, "mcp_url=" + foreign)
            self.assertEqual(error.exception.status, 400)
            with self.assertRaises(Fault):
                agents.handle(self.server, "owner", "POST", write, args | {"mcp_url": foreign})
        with self.assertRaises(Fault):
            agents.handle(self.server, "owner", "GET", listing, {}, "mcp_url=" + url + "&mcp_url=" + url)
        with self.assertRaises(Fault) as stale:
            agents.handle(self.server, "owner", "POST", write, args | {"dry_run": False})
        self.assertEqual(stale.exception.status, 409)
        preview = agents.handle(self.server, "owner", "POST", write, args)
        self.assertIn(url, preview["diff"])
        payload = args | {"dry_run": False, "expected_revision": preview["config_revision"]}
        applied = agents.handle(self.server, "owner", "POST", write, payload)
        self.assertTrue(applied["applied"])
        self.assertIn(url, (self.home / ".codex/config.toml").read_text())

    def test_custom_codex_home_targets_same_file_and_forbids_out_of_scope(self):
        from desk import external_mcp_clients
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home / "work-profile")}):
            _, destination = external_mcp_clients._target("codex")
            self.sync("codex", apply=True)
            self.assertEqual(destination, self.home / "work-profile/config.toml")
            self.assertTrue(destination.exists())
            self.assertFalse((self.home / ".codex").exists())
            agents.restore_agent("codex", home=self.home)
            self.assertFalse(destination.exists())
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home.parent / "different-profile")}):
            with self.assertRaises(ValueError):
                self.sync("codex")
            with self.assertRaises(Fault):
                external_mcp_clients._target("codex")
            with self.assertRaises(Fault) as denied:
                external_mcp_clients.guard_snapshot("codex", [], agents.DEFAULT_MCP_URL)
            self.assertEqual(denied.exception.status, 409)

    def test_url_does_not_allow_credentials_or_parameters(self):
        for url in ("https://u:p@example.invalid", "http://localhost/mcp?x", "https://example.invalid/mcp#t",
                    "https://example.invalid:0/mcp", "http://localhost:1/\n", "https://x.invalid/\\bad"):
            with self.assertRaises(ValueError):
                agents._validate_mcp_url(url)
