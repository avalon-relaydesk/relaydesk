from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from desk.model_config import detect_agents, initialize, patch_agent_config, pool_template, restore_agent_config, snippet
from desk.model_gateway import Gateway
import tomllib


class ModelProfileTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "isolated"

    def test_concurrent_complete_publication_and_idempotency_without_overwriting_edits(self):
        with ThreadPoolExecutor(4) as pool:
            states = list(pool.map(lambda _: initialize(self.path), range(4)))
        self.assertEqual(states.count("created"), 1)
        self.assertEqual(states.count("unchanged"), 3)
        self.assertEqual({p.name for p in self.path.iterdir()}, {
            "gateway.json", "relaydesk.config.toml", "hermes.yaml", "claude.sh"})
        if os.name != "nt":
            for p in (self.path, *self.path.iterdir()):
                self.assertFalse(stat.S_IMODE(p.stat().st_mode) & 0o077)
        target = self.path / "hermes.yaml"
        target.write_text("someone edited this\n")
        with self.assertRaisesRegex(ValueError, "保留"):
            initialize(self.path)
        self.assertEqual(target.read_text(), "someone edited this\n")

    def test_single_enabled_route_does_not_read_unselected_settings(self):
        initialize(self.path)
        cfg = json.loads((self.path / "gateway.json").read_text())
        values = {"RELAYDESK_MODEL_KEY": "fixture-only" * 4, "RELAYDESK_ENABLED_MODELS": "relay-hermes",
                  "RELAY_HERMES_UPSTREAM_MODEL": "synthetic-model", "RELAY_HERMES_UPSTREAM_KEY": "synthetic-secret",
                  "RELAY_HERMES_UPSTREAM_BASE": "https://test.example/v1"}
        gateway = Gateway(cfg, values)
        self.assertEqual(list(gateway.routes), ["relay-hermes"])
        dest, _ = gateway.prepare("chat", {"model": "relay-hermes", "messages": []}, {})
        self.assertEqual(json.loads(dest.data)["model"], "synthetic-model")
        self.assertEqual(dest.full_url, "https://test.example/v1/chat/completions")
        for p in self.path.iterdir():
            self.assertNotIn("synthetic-secret", p.read_text())
        with self.assertRaisesRegex(ValueError, "RELAY_HERMES_UPSTREAM_MODEL"):
            Gateway(cfg, values | {"RELAY_HERMES_UPSTREAM_MODEL": ""})
        with self.assertRaisesRegex(ValueError, "unknown route"):
            Gateway(cfg, values | {"RELAYDESK_ENABLED_MODELS": "relay-unknown"})

    def test_detect_agents_surgical_patch_and_avalon_backup_rollback(self):
        fake_home = self.path / "fake-home"
        codex_cfg = fake_home / ".codex" / "config.toml"
        claude_cfg = fake_home / ".claude" / "settings.json"
        hermes_cfg = fake_home / ".hermes" / "config.yaml"
        gemini_cfg = fake_home / ".gemini" / "settings.json"

        codex_cfg.parent.mkdir(parents=True)
        claude_cfg.parent.mkdir(parents=True)
        hermes_cfg.parent.mkdir(parents=True)

        orig_codex = (
            'model = "old-model"\n'
            'approval_policy = "on-request"\n\n'
            '[mcp_servers.relay]\n'
            'command = "python3"\n'
        )
        orig_claude = json.dumps({"permissions": {"allow": ["Read"]}, "env": {"EXISTING": "1"}}, indent=2) + "\n"
        orig_hermes = "theme: dark\n"

        codex_cfg.write_text(orig_codex, encoding="utf-8")
        claude_cfg.write_text(orig_claude, encoding="utf-8")
        hermes_cfg.write_text(orig_hermes, encoding="utf-8")

        # Read-only detect_agents finds existing files without mutating anything.
        detected = detect_agents(home=fake_home)
        self.assertTrue(detected["codex"]["exists"])
        self.assertFalse(detected["codex"]["patched"])
        self.assertTrue(detected["claude"]["exists"])
        self.assertFalse(detected["gemini"]["exists"])
        self.assertEqual(codex_cfg.read_text(encoding="utf-8"), orig_codex)

        # Patch codex TOML surgically (preserves unrelated settings & [mcp_servers.relay])
        res_codex = patch_agent_config("codex", codex_cfg, model="smart-pool", port=8771)
        self.assertEqual(res_codex["status"], "patched")
        self.assertTrue(Path(res_codex["backup"]).is_file())
        parsed_codex = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
        self.assertEqual(parsed_codex["model_provider"], "relaydesk")
        self.assertEqual(parsed_codex["model"], "smart-pool")
        self.assertEqual(parsed_codex["approval_policy"], "on-request")
        self.assertEqual(parsed_codex["mcp_servers"]["relay"]["command"], "python3")
        self.assertEqual(parsed_codex["model_providers"]["relaydesk"]["base_url"], "http://127.0.0.1:8771/v1")

        # Second patch updates model without overwriting the true original .avalon-backup!
        patch_agent_config("codex", codex_cfg, model="fast-pool", port=8772)
        self.assertEqual(tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["model"], "fast-pool")
        self.assertEqual(Path(res_codex["backup"]).read_text(encoding="utf-8"), orig_codex)

        # Rollback restores exact original bytes and removes .avalon-backup
        restored = restore_agent_config(codex_cfg)
        self.assertEqual(restored["status"], "restored")
        self.assertEqual(codex_cfg.read_text(encoding="utf-8"), orig_codex)
        self.assertFalse(Path(res_codex["backup"]).exists())

        # Patch claude JSON surgically (preserves permissions + existing env) and restore
        patch_agent_config("claude", claude_cfg, model="smart-pool", port=8771)
        patched_claude = json.loads(claude_cfg.read_text(encoding="utf-8"))
        self.assertEqual(patched_claude["permissions"], {"allow": ["Read"]})
        self.assertEqual(patched_claude["env"]["EXISTING"], "1")
        self.assertEqual(patched_claude["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:8771")
        self.assertTrue(detect_agents(home=fake_home)["claude"]["patched"])
        restore_agent_config(claude_cfg)
        self.assertEqual(claude_cfg.read_text(encoding="utf-8"), orig_claude)

        # Patch hermes YAML idempotently and restore
        patch_agent_config("hermes", hermes_cfg, model="smart-pool", port=8771)
        patch_agent_config("hermes", hermes_cfg, model="smart-pool", port=8779)
        hermes_text = hermes_cfg.read_text(encoding="utf-8")
        self.assertEqual(hermes_text.count("# BEGIN AVALON GATEWAY"), 1)
        self.assertIn("theme: dark", hermes_text)
        self.assertIn("8779", hermes_text)
        restore_agent_config(hermes_cfg)
        self.assertEqual(hermes_cfg.read_text(encoding="utf-8"), orig_hermes)

        # Patch missing gemini file -> creates file; restore removes created file cleanly
        res_gem = patch_agent_config("gemini", gemini_cfg, model="auto/gemini-2.5-pro", port=8771)
        self.assertTrue(res_gem["created_new"])
        self.assertTrue(gemini_cfg.is_file())
        self.assertEqual(json.loads(gemini_cfg.read_text(encoding="utf-8"))["env"]["GOOGLE_GEMINI_BASE_URL"], "http://127.0.0.1:8771/v1beta")
        res_gem_restore = restore_agent_config(gemini_cfg)
        self.assertEqual(res_gem_restore["status"], "removed_created")
        self.assertFalse(gemini_cfg.exists())

        # Symlink refusal (skip symlink creation on unprivileged Windows lacking SeCreateSymbolicLinkPrivilege)
        link_path = fake_home / "link.json"
        try:
            link_path.symlink_to(claude_cfg)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
        else:
            with self.assertRaisesRegex(ValueError, "symlink"):
                patch_agent_config("claude", link_path, model="smart-pool", port=8771)

        # Gemini snippet & pool_template Gateway validation
        self.assertIn("GOOGLE_GEMINI_BASE_URL=", snippet("gemini", "smart-pool", 8771))
        tpl_env = {
            "RELAYDESK_MODEL_KEY": "template-gateway-key-0123456789",
            "PRIMARY_UPSTREAM_MODEL": "gpt-5",
            "PRIMARY_UPSTREAM_BASE": "https://primary.example/v1",
            "PRIMARY_UPSTREAM_KEY": "primary-key-fixture",
            "FALLBACK_UPSTREAM_MODEL": "claude-sonnet-4",
            "FALLBACK_UPSTREAM_BASE": "https://fallback.example/v1",
            "FALLBACK_UPSTREAM_KEY": "fallback-key-fixture",
        }
        gw = Gateway(pool_template(), tpl_env)
        self.assertIn("smart-pool", gw.pools)
        self.assertEqual(gw.pools["smart-pool"].strategy, "smart")
