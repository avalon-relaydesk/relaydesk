"""First-time MCP setup with isolated actors and local configuration previews."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from desk import admin, handoff_mcp


class MCPBootstrapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "Avalon source"
        self.state = self.root.parent / "private state"

    def config(self, client, **kwargs):
        return handoff_mcp.client_config(
            client, repo_root=self.root, state=self.state, actor="backend", **kwargs
        )

    def test_fresh_setup_and_repeated_registration_keep_independent_credentials(self):
        admin.init(self.state)
        self.assertEqual(set(admin.list_identities(self.state)), {"owner"})
        for actor, name in (("backend", "Codex"), ("antigravity", "Antigravity")):
            args = ["init-actor", "--state", str(self.state), "--actor", actor,
                    "--name", name, "--location", "Demo", "--scopes", "demo"]
            for expected in ("created", "exists"):
                output = io.StringIO()
                with redirect_stdout(output):
                    handoff_mcp.main(args)
                result = json.loads(output.getvalue())
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["scopes"], ["demo"])
                token_file = self.state / "tokens" / actor
                self.assertEqual(result["token_file"], str(token_file))
                token = token_file.read_text(encoding="utf-8").strip()
                self.assertTrue(token and token not in output.getvalue())
                if expected == "created":
                    original = token
                else:
                    self.assertTrue(original == token, "Repeated registration rotated a token")
        identities = admin.list_identities(self.state)
        self.assertEqual(set(identities), {"owner", "backend", "antigravity"})
        self.assertEqual(len({info["token_hash"] for info in identities.values()}), 3)
        for actor, client in (("backend", "codex"), ("antigravity", "antigravity")):
            output = io.StringIO()
            with redirect_stdout(output):
                handoff_mcp.main(["client-config", "--client", client, "--actor", actor,
                                  "--state", str(self.state)])
            token = (self.state / "tokens" / actor).read_text(encoding="utf-8").strip()
            self.assertTrue(token not in output.getvalue())
            self.assertIn("avalon-" + actor, output.getvalue())

    def test_windows_and_posix_interpreters_keep_absolute_state_and_token_paths(self):
        for executable in ("Scripts/python.exe", "bin/python"):
            with self.subTest(executable=executable):
                python = self.root / ".mcp-venv" / executable
                python.parent.mkdir(parents=True)
                python.touch()
                entry = json.loads(self.config("antigravity"))["mcpServers"]["avalon-backend"]
                self.assertEqual(entry["command"], str(python))
                self.assertEqual(entry["env"]["PYTHONPATH"], str(self.root))
                args = entry["args"]
                command = self.config("codex")
                self.assertIn(f'-- "{python}"', command)
                for option, path in (("--state", self.state), ("--token-file", self.state / "tokens" / "backend")):
                    self.assertEqual(args[args.index(option) + 1], str(path))
                    self.assertIn(f'{option} "{path}"', command)
                python.unlink()

    def test_preview_before_venv_creation_uses_native_path(self):
        entry = json.loads(self.config("claude"))["mcpServers"]["avalon-backend"]
        relative = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        self.assertEqual(entry["command"], str(self.root / ".mcp-venv" / relative))
        self.assertFalse(self.root.exists())
        self.assertFalse(self.state.exists())

    def test_http_configuration_remains_independent_of_local_paths(self):
        entry = json.loads(self.config("claude", transport="http"))["mcpServers"]["avalon-backend"]
        self.assertEqual(entry, {
            "type": "http",
            "url": "http://127.0.0.1:8775/mcp",
            "headers": {"Authorization": "Bearer ${RELAYDESK_ACTOR_TOKEN}"},
        })
        self.assertNotIn(str(self.state), self.config("codex", transport="http"))


if __name__ == "__main__":
    unittest.main()
