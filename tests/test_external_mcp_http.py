"""End-to-end desk HTTP test on ephemeral loopback ports and an isolated home."""
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from desk.admin import init
from desk.server import Relay
from tests.test_external_mcp_transport import _Server

_HOST = "127.0.0.1"
_ROOT = "/api/external-mcp"


class ExternalMcpHTTPTests(unittest.TestCase):
    def start(self, srv):
        worker = threading.Thread(target=srv.serve_forever, args=(.02,), daemon=True)
        worker.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(srv.shutdown)
        return srv

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="avalon-external-mcp-")))
        state = root / ".relay"
        self.home = root / "home"
        self.home.mkdir()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, {
            "AVALON_STATE_DIR": str(state), "RELAYDESK_STATE_DIR": str(state), "AVALON_DISABLE_LAN_PEER": "1",
            "USERPROFILE": str(self.home), "HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex"),
            "APPDATA": str(self.home / "Roaming"), "LOCALAPPDATA": str(self.home / "Local"),
        }))
        self.enterContext(patch("socket.getfqdn", return_value="localhost"))
        init(state, seed_demo=True)
        self.tokens = {name: (state / "tokens" / name).read_text(encoding="utf-8").strip() for name in ("owner", "backend")}
        self.relay = self.start(Relay((_HOST, 0), state, enable_peer_runtime=False))
        self.remote = self.start(ThreadingHTTPServer((_HOST, 0), _Server))
        self.remote.calls = []
        self.remote.case = "sse"

    def api(self, method="GET", path=_ROOT, data=None, *, expect=200, actor="owner", extra=None):
        connection = http.client.HTTPConnection(_HOST, self.relay.server_port, timeout=10)
        try:
            headers = {"Authorization": "Bearer " + self.tokens[actor], "Content-Type": "application/json", **(extra or {})}
            connection.request(method, path, json.dumps(data) if data is not None else None, headers)
            response = connection.getresponse()
            raw = response.read()
            self.assertEqual(response.status, expect, raw)
            self.assertNotIn(b"private-detail", raw)
            self.assertNotIn(self.tokens[actor].encode(), raw)
            return json.loads(raw)
        finally:
            connection.close()

    def test_owner_register_check_attach_revoke_and_remove(self):
        self.api(actor="backend", expect=403)
        self.api(extra={"X-Forwarded-For": "127.0.0.1"}, expect=403)
        self.api(path=_ROOT + "?url=bad", expect=400)
        first = self.api()
        url = f"http://127.0.0.1:{self.remote.server_port}/team/mcp"
        data = {"action": "create", "name": "Docs", "url": url, "revision": first["revision"]}
        created = self.api("PUT", data=data)
        self.assertEqual(self.api(), created)
        self.assertEqual(self.remote.calls, [])
        item = created["items"][0]
        body = {"id": item["id"], "revision": created["revision"]}
        self.api("POST", _ROOT + "/check", body, actor="backend", expect=403)
        active = self.api("POST", _ROOT + "/check", body)
        self.assertEqual(active["items"][0]["check"]["tools"], ["read", "search"])
        target = self.home / ".cursor" / "mcp.json"
        for op in ("apply", "revert"):
            inputs = {"id": item["id"], "client": "cursor", "revision": active["revision"]}
            preview = self.api("POST", _ROOT + "/preview", inputs)
            self.assertEqual(preview["operation"], op)
            self.assertEqual(target.exists(), op == "revert")
            active = self.api("POST", _ROOT + "/" + op, {**inputs, "preview": preview["preview"], "confirm": True})
            if op == "apply":
                self.assertIn(url, target.read_text(encoding="utf-8"))
                self.api("POST", "/api/agents/restore", {"agent_id": "cursor"}, expect=409)
        self.assertFalse(target.exists())
        for action in ("disable", "delete"):
            active = self.api("PUT", data={"action": action, "id": item["id"], "revision": active["revision"]})
        self.assertEqual(active["items"], [])
        self.assertEqual(len(self.remote.calls), 4)
