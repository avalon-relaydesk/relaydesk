"""Tests for desk.agent_adapters (unified personal & coding agent adapter hub)."""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from desk import agent_adapters


REPO_ROOT = Path(__file__).resolve().parents[1]


class AgentAdaptersTests(unittest.TestCase):
    def test_version_probe_does_not_inherit_relay_input(self):
        result = subprocess.CompletedProcess([], 0, stdout="Agent 1.0", stderr="")
        for filename in ("agent.exe", "agent.cmd"):
            with self.subTest(filename=filename), patch.object(subprocess, "run", return_value=result) as run:
                version = agent_adapters._probe_version(
                    Path(filename), home=REPO_ROOT, use_cache=False
                )
                self.assertEqual(version, "Agent 1.0")
                self.assertEqual(run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

    def test_sanitize_version_strips_paths_and_private_material(self):
        fake_home = Path("/tmp/fake-user-home-xyz")
        raw = (
            "Hermes Agent v0.23.2 (2026.9.24)\n"
            f"Install directory: {fake_home}/.local/share/hermes/source\n"
        )
        ver = agent_adapters.sanitize_version(raw, home=fake_home)
        self.assertEqual(ver, "Hermes Agent v0.23.2 (2026.9.24)")

        dirty = "Tool 1.0 (/home/alice/secret Bearer tok123456789)"
        cleaned = agent_adapters.sanitize_version(dirty)
        self.assertNotIn("/home/alice", cleaned)
        self.assertNotIn("tok123456789", cleaned)

    def test_list_agents_schema_and_home_masking(self):
        with tempfile.TemporaryDirectory(prefix="avalon-adapters-") as tmp:
            root = Path(tmp)
            fake_home = root / "home-secret-user"
            fake_state = root / "state"
            fake_bin = root / "bin"
            fake_home.mkdir()
            fake_state.mkdir()
            fake_bin.mkdir()

            # Create a fake executable CLI in PATH and a fake project-local gemini binary.
            if os.name == "nt":
                fake_codex = fake_bin / "codex.cmd"
                fake_codex.write_text("@echo off\r\necho codex-cli 0.99.0-test\r\n", encoding="utf-8")
                local_gemini = root / ".relay/agent-tools/npm/node_modules/.bin/gemini.cmd"
                local_gemini.parent.mkdir(parents=True)
                local_gemini.write_text("@echo off\r\necho 0.72.0-local\r\n", encoding="utf-8")
            else:
                fake_codex = fake_bin / "codex"
                fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.99.0-test'\n", encoding="utf-8")
                fake_codex.chmod(0o755)
                local_gemini = root / ".relay/agent-tools/npm/node_modules/.bin/gemini"
                local_gemini.parent.mkdir(parents=True)
                local_gemini.write_text("#!/bin/sh\necho '0.72.0-local'\n", encoding="utf-8")
                local_gemini.chmod(0o755)

            report = agent_adapters.list_agents(
                state=fake_state,
                repo_root=root,
                home=fake_home,
                path_env=str(fake_bin),
                use_cache=False,
            )
            self.assertTrue(report["available"])
            self.assertGreaterEqual(len(report["agents"]), 13)
            by_id = {item["id"]: item for item in report["agents"]}

            self.assertTrue(by_id["codex"]["installed"])
            self.assertTrue(by_id["codex"]["binary_found"])
            self.assertEqual(by_id["codex"]["version"], "codex-cli 0.99.0-test")
            self.assertEqual(by_id["codex"]["binary_source"], "system")

            self.assertTrue(by_id["gemini-cli"]["installed"])
            self.assertEqual(by_id["gemini-cli"]["version"], "0.72.0-local")
            self.assertEqual(by_id["gemini-cli"]["binary_source"], "project-local")

            # Public JSON must NEVER leak the raw fake_home path anywhere.
            serialized = json.dumps(report, ensure_ascii=False)
            self.assertNotIn(str(fake_home), serialized)
            self.assertNotIn("home-secret-user", serialized)

            required_keys = {
                "id", "name", "category", "installed", "version", "binary_found",
                "mcp_supported", "gateway_supported", "roundtable_supported",
                "mcp_configured", "config_path_display", "mcp_snippet", "gateway_snippet",
            }
            for item in report["agents"]:
                self.assertTrue(required_keys.issubset(item.keys()), f"missing keys on {item['id']}")
                self.assertIn(item["category"], {"coding", "personal", "cloud", "bridge"})

    def test_sync_dry_run_and_apply_with_backup_and_rollback_toml(self):
        with tempfile.TemporaryDirectory(prefix="avalon-sync-toml-") as tmp:
            home = Path(tmp) / "owner-home"
            cfg = home / ".codex" / "config.toml"
            cfg.parent.mkdir(parents=True)
            original = 'approval_policy = "on-request"\n\n[features]\ncustom = true\n'
            cfg.write_text(original, encoding="utf-8")

            preview = agent_adapters.sync_agent("codex", mode="both", dry_run=True, home=home)
            self.assertTrue(preview["changed"])
            self.assertFalse(preview["applied"])
            self.assertIn("~/.codex/config.toml", preview["config_path_display"])
            self.assertNotIn(str(home), preview["diff"])
            self.assertEqual(cfg.read_text(encoding="utf-8"), original)

            applied = agent_adapters.sync_agent("codex", mode="both", dry_run=False, home=home)
            self.assertTrue(applied["applied"])
            self.assertTrue(applied["synced"])
            self.assertEqual(applied["backup_display"], "~/.codex/config.toml.avalon-backup")

            parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed["approval_policy"], "on-request")
            self.assertTrue(parsed["features"]["custom"])
            self.assertEqual(parsed["model_provider"], "relaydesk")
            self.assertEqual(parsed["mcp_servers"]["avalon-codex"]["url"], "http://127.0.0.1:8775/mcp")

            # Second sync is idempotent.
            second = agent_adapters.sync_agent("codex", mode="both", dry_run=False, home=home)
            self.assertFalse(second["changed"])
            self.assertFalse(second["applied"])

            # Rollback restores original file byte-for-byte.
            rolled = agent_adapters.restore_agent("codex", home=home)
            self.assertEqual(rolled["status"], "restored")
            self.assertEqual(cfg.read_text(encoding="utf-8"), original)
            self.assertFalse((cfg.with_name(cfg.name + ".avalon-backup")).exists())

    def test_sync_json_and_yaml_agents_preserve_user_settings(self):
        with tempfile.TemporaryDirectory(prefix="avalon-sync-all-") as tmp:
            home = Path(tmp)
            # Pre-populate OpenClaw and Hermes configs with user keys.
            oc_cfg = home / ".openclaw" / "openclaw.json"
            oc_cfg.parent.mkdir(parents=True)
            oc_cfg.write_text(json.dumps({"commands": {"native": "auto"}}) + "\n", encoding="utf-8")

            hermes_cfg = home / ".hermes" / "config.yaml"
            hermes_cfg.parent.mkdir(parents=True)
            hermes_cfg.write_text("# user comment\ntheme: starlight\n", encoding="utf-8")

            isolated_env = {
                "APPDATA": str(home / "AppData" / "Roaming"),
                "LOCALAPPDATA": str(home / "AppData" / "Local"),
                "XDG_CONFIG_HOME": str(home / ".config"),
            }
            with patch.dict(os.environ, isolated_env):
                for aid in ("antigravity", "claude", "gemini-cli", "opencode", "openclaw", "hermes", "goose", "aider"):
                    res = agent_adapters.sync_agent(aid, mode="both", dry_run=False, home=home)
                    self.assertTrue(res["applied"], f"{aid} did not apply")
                    self.assertNotIn(str(home), res["diff"])

            # Verify OpenClaw has NO forbidden top-level avalon_gateway key and preserved user keys.
            oc_data = json.loads(oc_cfg.read_text(encoding="utf-8"))
            self.assertEqual(oc_data["commands"]["native"], "auto")
            self.assertNotIn("avalon_gateway", oc_data)
            self.assertIn("avalon-openclaw", oc_data["mcp"]["servers"])
            self.assertEqual(oc_data["models"]["providers"]["avalon"]["api"], "openai-completions")

            # Verify Antigravity uses serverUrl + disabled: false.
            agy_data = json.loads((home / ".gemini/config/mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(agy_data["mcpServers"]["avalon-antigravity"]["serverUrl"], "http://127.0.0.1:8775/mcp")
            self.assertFalse(agy_data["mcpServers"]["avalon-antigravity"]["disabled"])

            # Verify Hermes kept user comment + managed block and is detected as configured.
            h_text = hermes_cfg.read_text(encoding="utf-8")
            self.assertIn("# user comment", h_text)
            self.assertIn("theme: starlight", h_text)
            self.assertIn("avalon-hermes", h_text)

            # Verify newly created goose file rolls back cleanly by removing it.
            goose_cfg = home / ".config/goose/config.yaml"
            self.assertTrue(goose_cfg.is_file())
            rb = agent_adapters.restore_agent("goose", home=home)
            self.assertEqual(rb["status"], "removed_created")
            self.assertFalse(goose_cfg.exists())

    def test_sync_refuses_symlinks_and_unsafe_urls(self):
        with tempfile.TemporaryDirectory(prefix="avalon-sec-") as tmp:
            home = Path(tmp)
            secret = home / "outside.txt"
            secret.write_text("do-not-touch", encoding="utf-8")
            link_cfg = home / ".codex" / "config.toml"
            link_cfg.parent.mkdir(parents=True)
            try:
                os.symlink(secret, link_cfg)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
            else:
                with self.assertRaises(ValueError):
                    agent_adapters.sync_agent("codex", mode="mcp", dry_run=False, home=home)
                self.assertEqual(secret.read_text(encoding="utf-8"), "do-not-touch")

            with self.assertRaises(ValueError):
                agent_adapters.sync_agent("codex", mode="mcp", dry_run=True, home=home, mcp_url="http://example.com/mcp")
            with self.assertRaises(ValueError):
                agent_adapters.sync_agent("aider", mode="mcp", dry_run=True, home=home)

    def test_cli_adapter_status_output(self):
        with tempfile.TemporaryDirectory(prefix="avalon-cli-out-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            text = agent_adapters.cli_adapter_status(state=state, repo_root=REPO_ROOT, as_json=False)
            self.assertIn("Avalon Agent Ecosystem", text)
            self.assertIn("codex", text)
            raw_json = agent_adapters.cli_adapter_status(state=state, repo_root=REPO_ROOT, as_json=True)
            parsed = json.loads(raw_json)
            self.assertIn("agents", parsed)
            self.assertIn("summary", parsed)

    def test_live_isolated_gemini_and_goose_cli_handshake_if_present(self):
        gemini_bin = REPO_ROOT / ".relay/agent-tools/npm/node_modules/.bin/gemini"
        goose_bin = REPO_ROOT / ".relay/agent-tools/bin/goose"
        if not gemini_bin.is_file() or not goose_bin.is_file():
            self.skipTest("isolated project-local gemini/goose tools not installed")

        with tempfile.TemporaryDirectory(prefix="avalon-live-cli-") as tmp:
            home = Path(tmp)
            agent_adapters.sync_agent("gemini-cli", mode="both", dry_run=False, home=home, repo_root=REPO_ROOT)
            agent_adapters.sync_agent("goose", mode="both", dry_run=False, home=home, repo_root=REPO_ROOT)

            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "RELAYDESK_ACTOR_TOKEN": "test-placeholder-token",
            }
            p_gem = subprocess.run([str(gemini_bin), "mcp", "list"], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(p_gem.returncode, 0, p_gem.stderr)
            self.assertIn("avalon-gemini-cli", p_gem.stdout + p_gem.stderr)

            p_goose = subprocess.run([str(goose_bin), "info"], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(p_goose.returncode, 0, p_goose.stderr)
            self.assertIn("config.yaml", (p_goose.stdout + p_goose.stderr).lower())

            # Check permissions on newly created config files are owner-only (0600).
            if os.name != "nt":
                mode = stat.S_IMODE((home / ".gemini/settings.json").stat().st_mode)
                self.assertEqual(mode & 0o077, 0)

    def test_antigravity_desktop_only_fallback_preserves_binary_found_false(self):
        from desk import auto_discovery

        with tempfile.TemporaryDirectory(prefix="avalon-agy-desk-") as tmp:
            home = Path(tmp)
            state = home / ".relay"
            state.mkdir()

            # 1. Empty isolated home & empty PATH -> installed=False, binary_found=False
            res0 = agent_adapters.list_agents(state=state, repo_root=REPO_ROOT, home=home, path_env="", use_cache=False)
            agy0 = next(a for a in res0["agents"] if a["id"] == "antigravity")
            self.assertFalse(agy0["installed"])
            self.assertFalse(agy0["binary_found"])

            # 2. Desktop-only ~/.gemini/antigravity dir present (no headless agy CLI) -> installed=True, binary_found=False
            (home / ".gemini" / "antigravity").mkdir(parents=True)
            res1 = agent_adapters.list_agents(state=state, repo_root=REPO_ROOT, home=home, path_env="", use_cache=False)
            agy1 = next(a for a in res1["agents"] if a["id"] == "antigravity")
            self.assertTrue(agy1["installed"])
            self.assertFalse(agy1["binary_found"])
            self.assertEqual(agy1["binary_source"], "desktop-app")
            self.assertEqual(agy1["version"], "desktop-mcp")

            # 3. auto_discovery must NOT spawn a broken headless worker without binary_found
            disc = auto_discovery.sync_discovered_agents(
                state, repo_root=REPO_ROOT, home=home, path_env="", use_cache=False, register_identities=False
            )
            self.assertFalse(any(w["adapter"] == "antigravity" for w in disc.get("workers", [])))

    def test_windows_msix_codex_discovery_picks_latest_version(self):
        import sys
        from unittest import mock
        from desk import codex_reader

        with tempfile.TemporaryDirectory(prefix="avalon-msix-codex-") as tmp:
            base = Path(tmp)
            old_dir = base / "OpenAI.Codex_26.1000.0.0_x64__demo" / "app" / "resources"
            new_dir = base / "OpenAI.Codex_26.1212.4238.0_x64__demo" / "app" / "resources"
            old_dir.mkdir(parents=True)
            new_dir.mkdir(parents=True)
            (old_dir / "codex.exe").write_bytes(b"MZ")
            (new_dir / "codex.exe").write_bytes(b"MZ")

            packages = {
                "OpenAI.Codex_26.1000.0.0_x64__demo": str(old_dir.parents[1]),
                "OpenAI.Codex_26.1212.4238.0_x64__demo": str(new_dir.parents[1]),
                "Microsoft.WindowsTerminal_1.20.0.0_x64__demo": str(base),
            }

            class _FakeKey:
                def __init__(self, name: str | None = None):
                    self.name = name

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            class _FakeWinreg:
                HKEY_CURRENT_USER = object()

                def OpenKey(self, key, sub_key):
                    if key is self.HKEY_CURRENT_USER:
                        return _FakeKey(None)
                    return _FakeKey(sub_key)

                def EnumKey(self, key, index):
                    keys = list(packages.keys())
                    if index >= len(keys):
                        raise OSError("no more keys")
                    return keys[index]

                def QueryValueEx(self, key, value_name):
                    if value_name == "PackageRootFolder" and key.name in packages:
                        return packages[key.name], 1
                    raise OSError("missing")

            with mock.patch.object(codex_reader.os, "name", "nt"), \
                 mock.patch.dict(sys.modules, {"winreg": _FakeWinreg()}):
                dirs = codex_reader.windows_msix_codex_dirs()
                self.assertEqual(dirs, [new_dir, old_dir])

                with mock.patch.object(codex_reader.shutil, "which", return_value=None), \
                     mock.patch.dict(os.environ, {"APPDATA": "", "LOCALAPPDATA": "", "USERPROFILE": ""}, clear=False):
                    cmd = codex_reader._windows_codex_command()
                    self.assertEqual(cmd, [str(new_dir / "codex.exe")])


if __name__ == "__main__":
    unittest.main()
