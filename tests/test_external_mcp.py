"""Isolated external MCP registry and reversible client edits. Never open a user's home."""
import json
import os
from pathlib import Path
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from desk import external_mcp as registry
from desk.store import Fault

_ROOT = "/api/external-mcp"
_URL = "http://127.0.0.1:18234/dev/mcp"


class RegistryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "home"
        self.home.mkdir()
        self.codex = self.home / ".codex" / "config.toml"
        self.cursor = self.home / ".cursor" / "mcp.json"
        self.state = Path(folder.name) / "isolated"
        self.server = SimpleNamespace(state=self.state, server_address=("127.0.0.1", 18301), worker_only=False,
                                      mcp_http_port=18302, model_gateway_port=18303, saber_port=18304,
                                      peer_server=SimpleNamespace(server_port=18305),
                                      store=SimpleNamespace(owner_id="owner", is_collaborator=Mock(return_value=False),
                                                            check_access=Mock()))
        for guard in (patch.object(Path, "home", return_value=self.home),
                      patch.dict(os.environ, {"CODEX_HOME": str(self.codex.parent),
                                              "APPDATA": str(self.home / "Roaming"),
                                              "LOCALAPPDATA": str(self.home / "Local")}),
                      patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")),
                      patch.object(registry.transport, "_dial", side_effect=AssertionError("unexpected socket")),
                      patch("subprocess.Popen", side_effect=AssertionError("unexpected executable"))):
            guard.start()
            self.addCleanup(guard.stop)
        self.snapshot = self.get()

    def get(self):
        return registry.handle(self.server, "owner", "GET", _ROOT, None)

    def change(self, *, path="", **data):
        output = registry.handle(self.server, "owner", "POST" if path else "PUT", _ROOT + path,
                                 {"revision": self.snapshot["revision"], **data})
        if path != "/preview":
            self.snapshot = output
        return output

    def create(self, url=_URL, auth=False):
        return self.change(action="create", url=url, auth=auth, name="示例工具")["items"][-1]["id"]

    def check(self, key):
        result = {"status": "ok", "protocol": "2025-11-25", "tools": ["read_docs"], "hidden": 0}
        with patch.object(registry.transport, "check", return_value=result):
            self.change(path="/check", id=key)

    def preview(self, key, client):
        return self.change(path="/preview", id=key, client=client)

    def accept(self, key, spec):
        return self.change(path="/" + spec["operation"], id=key, client=spec["client"],
                           preview=spec["preview"], confirm=True)

    def test_loopback_owner_only_all_operations_query_and_method_guards(self):
        self.assertFalse(self.state.exists())
        for attr, value in (("authority", "mobile.test"), ("worker_only", True),
                            ("server_address", ("0.0.0.0", 18301))):
            with patch.object(self.server, attr, value, create=True):
                for method, path in (("GET", ""), ("PUT", ""), ("POST", "/apply"), ("POST", "/check")):
                    with self.assertRaises(Fault) as err:
                        registry.handle(self.server, "owner", method, _ROOT + path, {})
                    self.assertEqual(err.exception.status, 403)
        with self.assertRaises(Fault):
            registry.handle(self.server, "owner", "GET", _ROOT, {}, "url=other")
        with self.assertRaises(Fault):
            registry.handle(self.server, "member", "GET", _ROOT, None)
        with self.assertRaises(Fault):
            registry.handle(self.server, "owner", "GET", _ROOT + "/check", {})
        self.server.store.is_collaborator.return_value = True
        with self.assertRaises(Fault):
            self.get()
        self.server.store.is_collaborator.return_value = False
        self.server.store.check_access.side_effect = Fault(403, "revoked")
        with self.assertRaises(Fault):
            self.get()
        self.assertFalse(self.state.exists())

    def test_no_probe_on_save_conflict_pause_update_delete_and_recheck(self):
        initial = self.snapshot["revision"]
        key = self.create()
        self.assertIsNone(self.get()["items"][0]["check"])
        with self.assertRaises(Fault) as stale:
            self.change(action="disable", id=key, revision=initial)
        self.assertEqual(stale.exception.status, 409)
        with self.assertRaises(Fault):
            self.create()
        with self.assertRaises(Fault):
            self.preview(key, "cursor")
        self.check(key)
        self.assertTrue(self.get()["items"][0]["verified"])
        with patch.object(registry.time, "time", return_value=8_000_000_000):
            self.assertFalse(self.get()["items"][0]["verified"])
            with self.assertRaises(Fault):
                self.preview(key, "codex")
        self.change(action="disable", id=key)
        with self.assertRaises(Fault):
            self.change(path="/check", id=key)
        self.change(action="enable", id=key)
        self.assertFalse(self.get()["items"][0]["verified"])
        self.change(action="update", id=key, name="New", url="https://tools.example.com/v1/mcp", auth=True)
        old = self.get()["items"][0]["token_env"]
        self.change(action="update", id=key, name="New", url="https://tools.example.com/v2/mcp")
        self.assertNotEqual(old, self.get()["items"][0]["token_env"])
        self.change(action="delete", id=key)
        self.assertEqual(self.get()["items"], [])

    def test_no_arbitrary_path_address_or_command_even_on_check(self):
        for port in (8765, 8768, 8771, 8775, 18301, 18302, 18303, 18304, 18305):
            with self.assertRaises(Fault):
                self.create(f"http://127.0.0.1:{port}/mcp")
        for extra in ({"command": "bad"}, {"headers": {}}, {"token_env": "OTHER"}, {"auth": 1}):
            with self.assertRaises(Fault):
                self.change(action="create", url=_URL, name="valid", **extra)
        key = self.create()
        for path in ("/check", "/call", "/preview", "/apply", "/revert"):
            with self.assertRaises(Fault):
                self.change(path=path, id=key, url=_URL, method="tools/call", client="../other")
        self.server.mcp_http_port = 18234
        with self.assertRaises(Fault):
            self.change(path="/check", id=key)
        self.assertFalse(self.codex.exists())
        self.assertFalse(self.cursor.exists())

    def test_codex_preview_stale_ticket_managed_block_only_and_revert(self):
        key = self.create()
        self.check(key)
        self.codex.parent.mkdir()
        old = b'# intact\r\n[mcp_servers.avalon]\r\nbearer_token_env_var="private-unrelated"\r\n'
        self.codex.write_bytes(old)
        spec = self.preview(key, "codex")
        self.assertEqual(self.codex.read_bytes(), old)
        self.assertNotIn("private-unrelated", json.dumps(spec))
        self.assertNotIn("RELAYDESK", json.dumps(spec))
        with self.assertRaises(Fault):
            self.change(path="/apply", id=key, client="codex", preview=spec["preview"], confirm=1)
        self.codex.write_bytes(old + b"# other\n")
        with self.assertRaises(Fault):
            self.accept(key, spec)
        spec = self.preview(key, "codex")
        self.accept(key, spec)
        servers = tomllib.loads(self.codex.read_text())["mcp_servers"]
        self.assertEqual(servers["avalon-ext-" + key], {"url": _URL})
        self.assertIn("avalon", servers)
        for action in ("disable", "delete"):
            with self.assertRaises(Fault):
                self.change(id=key, action=action)
        with self.assertRaises(Fault):
            self.change(id=key, action="update", name="new", url=_URL.replace("18234", "19234"))
        self.codex.write_bytes(self.codex.read_bytes() + b"# later\n")
        self.accept(key, self.preview(key, "codex"))
        self.assertEqual(self.codex.read_bytes(), old + b"# other\n# later\n")
        self.assertFalse(any(p.name.endswith("backup") for p in self.codex.parent.iterdir()))

    def test_cursor_existing_secrets_and_two_entry_out_of_order_undo(self):
        self.cursor.parent.mkdir()
        for original in (b'{"other":"private-unrelated"}\r\n',
                         b'{ "mcpServers" : { "manual" : {"url":"private-unrelated"} \n }, "extra":[] }\n'):
            self.cursor.write_bytes(original)
            a, b = self.create(), self.create(_URL.replace("18234", "19234"))
            for key in (a, b):
                self.check(key)
                preview = self.preview(key, "cursor")
                self.assertNotIn("private-unrelated", json.dumps(preview))
                self.accept(key, preview)
            self.accept(a, self.preview(a, "cursor"))
            self.assertIn("avalon-ext-" + b, json.loads(self.cursor.read_text())["mcpServers"])
            self.accept(b, self.preview(b, "cursor"))
            self.assertEqual(self.cursor.read_bytes(), original)
            self.change(action="delete", id=a)
            self.change(action="delete", id=b)

    def test_new_file_cleanup_and_changed_entry_is_not_overwritten(self):
        key = self.create()
        self.check(key)
        self.accept(key, self.preview(key, "cursor"))
        self.assertTrue(self.cursor.exists())
        data = self.cursor.read_bytes()
        modified = data.replace(b"18234", b"19998")
        self.cursor.write_bytes(modified)
        with self.assertRaises(Fault):
            self.preview(key, "cursor")
        self.assertEqual(self.cursor.read_bytes(), modified)
        self.cursor.write_bytes(data.replace(("avalon-ext-" + key).encode(), b"renamed"))
        with self.assertRaises(Fault):
            self.preview(key, "cursor")
        self.assertEqual(self.get()["items"][0]["clients"], ["cursor"])
        self.cursor.write_bytes(data)
        self.accept(key, self.preview(key, "cursor"))
        self.assertFalse(self.cursor.exists())
        self.accept(key, self.preview(key, "codex"))
        self.accept(key, self.preview(key, "codex"))
        self.assertFalse(self.codex.exists())

    def test_cursor_existing_alternate_path_is_used_and_bound(self):
        alternate = self.home / ".config" / "Cursor" / "User" / "mcp.json"
        alternate.parent.mkdir(parents=True)
        alternate.write_bytes(b'{"other":true}')
        key = self.create()
        self.check(key)
        self.accept(key, self.preview(key, "cursor"))
        self.assertFalse(self.cursor.exists())
        self.assertIn(key, alternate.read_text())
        self.cursor.parent.mkdir()
        self.cursor.write_bytes(b"{}")
        with self.assertRaises(Fault):
            self.preview(key, "cursor")
        self.assertIn(key, alternate.read_text())

    def test_refuse_malformed_duplicate_hardlink_or_other_home(self):
        key = self.create()
        self.check(key)
        self.cursor.parent.mkdir()
        for data in (b'{"mcpServers":{},"mcpServers":{}}', b'{"mcpServers": [', b'{"mcpServers":[]}'):
            self.cursor.write_bytes(data)
            with self.assertRaises(Fault):
                self.preview(key, "cursor")
            self.assertEqual(self.cursor.read_bytes(), data)
        self.cursor.write_bytes(b"{}")
        stat = Path.stat

        def linked(path, **kwargs):
            info = stat(path, **kwargs)
            return SimpleNamespace(st_nlink=2) if path == self.cursor and not kwargs else info

        with patch.object(Path, "stat", linked), self.assertRaises(Fault):
            self.preview(key, "cursor")
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home.parent / "another")}):
            with self.assertRaises(Fault):
                self.preview(key, "codex")

    def test_dedicated_env_only_codex_and_no_plaintext_anywhere(self):
        key = self.create("https://tools.example.com/abc/mcp", auth=True)
        variable = self.snapshot["items"][0]["token_env"]
        with patch.dict(os.environ, {variable: "synthetic-credential-123456789"}):
            self.check(key)
            with patch.dict(os.environ, {variable: "changed-credential"}):
                self.assertFalse(self.get()["items"][0]["verified"])
                with self.assertRaises(Fault):
                    self.preview(key, "codex")
            with self.assertRaises(Fault):
                self.preview(key, "cursor")
            self.accept(key, self.preview(key, "codex"))
            self.assertIn(variable, self.codex.read_text())
            self.assertNotIn("RELAYDESK", self.codex.read_text())
            self.assertNotIn("synthetic-credential", self.codex.read_text())
            self.assertNotIn("synthetic-credential", (self.state / "external-mcp/instances.json").read_text())

    def test_codex_home_changed_does_not_release_old_config(self):
        key = self.create()
        self.check(key)
        self.accept(key, self.preview(key, "codex"))
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home / "alternate")}):
            with self.assertRaises(Fault):
                self.preview(key, "codex")
            with self.assertRaises(Fault):
                self.change(action="delete", id=key)
        self.assertIn(key, self.codex.read_text())
        self.accept(key, self.preview(key, "codex"))
        self.assertFalse(self.codex.exists())

    def test_whole_file_guard_old_safe_backup_and_revoke_in_order(self):
        guard = registry.guard_agent_write
        apply = {"agent_id": " codex ", "dry_run": False}
        restore = {"id": "codex"}
        with guard(self.server, "/api/agents/sync", apply):
            self.codex.parent.mkdir()
            self.codex.write_text('title = "other"\n')
            backup = self.codex.with_name("config.toml.avalon-backup")
            backup.write_text('title = "earlier"\n')
        key = self.create()
        self.check(key)
        self.accept(key, self.preview(key, "codex"))
        with guard(self.server, "/api/agents/sync", {**apply, "dry_run": True}):
            pass
        for path, payload in (("/api/agents/sync", apply), ("/api/agents/restore", restore)):
            with self.assertRaises(Fault), guard(self.server, path, payload):
                self.fail("whole-file operations must not replace active grants")
        self.accept(key, self.preview(key, "codex"))
        with guard(self.server, "/api/agents/restore", restore):
            self.assertEqual(backup.read_text(), 'title = "earlier"\n')
            with self.assertRaises(Fault):
                self.change(action="disable", id=key)
        self.change(action="disable", id=key)
        self.change(action="delete", id=key)

    def test_dormant_snapshots_cannot_restore_names_or_authentication(self):
        self.codex.parent.mkdir()
        self.cursor.parent.mkdir()
        fixture_env = "AVALON_MCP_123"
        for dest, client, stale in (
            (self.codex, "codex", '[mcp_servers.avalon-ext-abc]\nurl = "https://other.example/mcp"'),
            (self.codex, "codex", f'[mcp_servers.changed]\nbearer_token_env_var = "{fixture_env}"'),
            (self.cursor, "cursor", '{"mcpServers":{"avalon-\\u0065xt-abc":{}}}'),
            (self.cursor, "cursor", '{"mcpServers":{"x":{"url":"https://other.example/mcp",'
                                     '"headers":{"Authorization":"Bearer $RELAYDESK_ACTOR_TOKEN"}}}}'),
        ):
            backup = dest.with_name(dest.name + ".avalon-backup")
            backup.write_text(stale)
            with self.assertRaises(Fault) as exc:
                with registry.guard_agent_write(self.server, "/api/agents/restore", {"agent_id": client}):
                    self.fail("must not allow a stale credential to return")
            self.assertNotIn(fixture_env, str(exc.exception))
            self.assertEqual(backup.read_text(), stale)
            self.assertFalse(dest.exists())

    def test_missing_or_changed_file_during_commit_does_not_record_access(self):
        key = self.create()
        self.check(key)
        preview = self.preview(key, "codex")
        commit = registry.clients.Edit.commit

        def concurrent(edit):
            self.codex.parent.mkdir()
            self.codex.write_text("# writer")
            commit(edit)

        with patch.object(registry.clients.Edit, "commit", concurrent), self.assertRaises(Fault):
            self.accept(key, preview)
        self.assertEqual(self.codex.read_text(), "# writer")
        self.assertEqual(self.get()["items"][0]["clients"], [])

    def test_known_credentials_rejected_and_later_collision_can_still_be_revoked(self):
        secret = "syntheticOpaqueValue21"
        url = f"https://tools.example.com/{secret}/mcp"
        with patch.dict(os.environ, {"RELAYDESK_ACTOR_TOKEN": secret}):
            with self.assertRaises(Fault):
                self.create(url)
            with self.assertRaises(Fault):
                self.change(action="create", name=secret, url=_URL)
        key = self.create(url)
        self.check(key)
        self.accept(key, self.preview(key, "cursor"))
        self.server.model_gateway_key = secret
        self.assertNotIn(secret, json.dumps(self.get()))
        with self.assertRaises(Fault):
            self.change(path="/check", id=key)
        with self.assertRaises(Fault):
            self.preview(key, "codex")
        undo = self.preview(key, "cursor")
        self.assertNotIn(secret, json.dumps(undo))
        self.accept(key, undo)
        self.assertFalse(self.cursor.exists())
        self.change(action="delete", id=key)

    def test_no_credential_reuse_and_filtered_tool_names_on_disk(self):
        key = self.create("https://tools.example.com/mcp", auth=True)
        variable = self.snapshot["items"][0]["token_env"]
        secret = "syntheticOpaqueToken"
        with patch.dict(os.environ, {"RELAYDESK_ACTOR_TOKEN": secret, variable: secret}):
            with self.assertRaises(Fault):
                self.change(path="/check", id=key)
        response = {"status": "ok", "protocol": "2025-11-25", "tools": [secret, "read"], "hidden": 0}
        with patch.dict(os.environ, {"RELAYDESK_ACTOR_TOKEN": secret}), \
                patch.object(registry.transport, "check", return_value=response):
            row = self.change(path="/check", id=key)["items"][0]
        self.assertEqual(row["check"]["tools"], ["read"])
        self.assertNotIn(secret, (self.state / "external-mcp/instances.json").read_text())
