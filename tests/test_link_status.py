"""Only owner-visible connectivity facts. No real network or profile access."""
import io
import json
from pathlib import Path
from types import SimpleNamespace as NS
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from desk import __version__, link_status as links
from desk.store import Fault


def peer(key="peer-2", seen=995.5, **fields):
    data = dict(node_id=key, role="worker", display_name="private-name", last_seen=seen,
                revoked_at="", active_transport="tailscale_direct", last_probe_at="2026-12-11T09:01:02.111+08:00",
                hostname="private-host", candidate_endpoints=["https://private-location.invalid"])
    return NS(**(data | fields))


def reply(service, **values):
    payload = json.dumps({"ok": True, "service": service, "secret": "private-value", **values}).encode()
    raw = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n" + payload
    return Mock(makefile=Mock(return_value=io.BytesIO(raw)))


class LinkTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = Path(directory.name)
        database = state / "test.sqlite"
        self.connect = lambda: sqlite3.connect(database)
        with self.connect() as db:
            db.execute("CREATE TABLE node_envelopes(target_node_id, updated_at, kind, status, content)")
            db.executemany("INSERT INTO node_envelopes VALUES (?,?,?,?,?)", [
                ("peer-2", "2026-12-11T01:02:00Z", "saber_command", "replied", "private-message"),
                ("peer-2", "2026-12-11T01:03:00Z", "ping", "replied", "private-message"),
                ("peer-2", "2026-12-15T01:03:00Z", "saber_command", "pending", "private-message"),
                ("peer-1", "2026-12-19T01:03:00Z", "saber_command", "rejected", "private-message"),
            ])
        db.close()
        self.server = NS(state=state, server_address=("127.0.0.1", 19210), worker_only=False,
                         store=NS(owner_id="owner", check_access=Mock()),
                         node_federation=NS(_connect=self.connect, list_nodes=Mock(return_value=[peer()])),
                         lan_discovery=NS(running=True, bound_port=19212),
                         peer_server=NS(running=True, server_address=("0.0.0.0", 19211), server_port=19211),
                         sync_engine=NS(get_status=Mock(return_value={
                             "ok": True, "background_running": True, "pending_outbox": 2, "conflict_count": 1,
                             "private-info": "private-value", "peers": [
                                 {"node_id": "peer-2", "last_sync_at": "2026-12-10T01:02:00Z",
                                  "pending_outbox": 2, "status": "pending", "scope": "private-id"}]})))
        for spec in (patch.dict("os.environ", {"RELAYDESK_MODEL_KEY": "", "RELAYDESK_MODEL_HOST": "",
                                               "RELAYDESK_MODEL_PORT": ""}), patch("time.time", return_value=1000)):
            spec.start()
            self.addCleanup(spec.stop)
        block = patch("socket.create_connection", side_effect=AssertionError("unexpected socket"))
        self.socket = block.start()
        self.addCleanup(block.stop)

    def request(self, check=False):
        method, path = ("POST", "verify") if check else ("GET", "overview")
        result = links.handle(self.server, "owner", method, "/api/connections/" + path, {})
        self.assertNotIn("private-", json.dumps(result))
        return result

    def test_passive_overview_separates_heartbeat_from_last_completed_reply(self):
        result = self.request()
        self.assertEqual(result["version"], __version__)
        self.assertFalse(result["checked"])
        self.assertEqual(result["sync"], {"running": True, "pending": 2, "conflicts": 1})
        self.assertEqual(result["nodes"], [{
            "id": "peer-2", "status": "online", "age_seconds": 4, "transport": "tailscale_direct",
            "last_probe": "2026-12-11T01:01:02+00:00", "last_reply": "2026-12-11T01:03:00+00:00",
            "last_saber_reply": "2026-12-11T01:02:00+00:00", "last_sync": "2026-12-10T01:02:00+00:00",
            "pending": 2, "sync_state": "pending"}])
        self.assertEqual(result["network"]["discovery"], {"port": 19212, "status": "listening"})
        self.assertEqual(result["network"]["peer"], {"port": 19211, "status": "listening"})
        self.socket.assert_not_called()
        self.server.store.check_access.assert_called_once_with("owner")

    def test_local_unpaired_revoked_unknown_latency_and_clock_skew(self):
        self.server.node_federation.list_nodes.return_value = [
            peer("private-me", role="hub"), peer("private-old", revoked_at="2026-01-01"),
            peer("private-?"), peer("peer-1", 0, active_transport="private-other", last_probe_at="invalid"),
            peer("peer-3", 9), peer("peer-4", 900), peer("peer-5", 1060), peer("peer-6", float("nan"))]
        nodes = self.request()["nodes"]
        self.assertEqual([row["status"] for row in nodes], ["unknown", "offline", "idle", "clock_skew", "unknown"])
        self.assertIsNone(nodes[0]["last_reply"])
        self.assertIsNone(nodes[0]["last_probe"])
        self.assertIsNone(nodes[-1]["age_seconds"])
        self.assertEqual(nodes[0]["transport"], "unknown")
        self.socket.assert_not_called()

    def test_missing_optional_tables_and_inactive_services_are_distinct(self):
        with self.connect() as db:
            db.execute("DROP TABLE node_envelopes")
        db.close()
        self.server.sync_engine.get_status.side_effect = sqlite3.OperationalError("private-sql")
        self.server.lan_discovery.running = self.server.peer_server.running = False
        failed = self.request()
        self.assertIsNone(failed["nodes"][0]["last_reply"])
        self.assertIsNone(failed["sync"])
        self.assertTrue(all(row == {"port": None, "status": "inactive"} for row in failed["network"].values()))
        self.server.node_federation.list_nodes.return_value = []
        self.assertEqual(self.request()["nodes"], [])
        self.server.node_federation.list_nodes.side_effect = OSError("private-network")
        self.assertIsNone(self.request()["nodes"])
        self.socket.assert_not_called()

    def test_explicit_probe_is_numeric_loopback_and_does_not_trigger_discovery(self):
        for port, version, state in [(19211, 1, "verified"), (19213, 1, "mismatch"), (19211, 2, "mismatch")]:
            tcp = reply("avalon-peer-endpoint", peer_port=port, version=version)
            self.socket.reset_mock()
            self.socket.side_effect = [reply("avalon-relaydesk"), tcp]
            result = self.request(True)
            self.assertTrue(result["checked"])
            self.assertEqual(result["network"]["peer"]["status"], state)
            self.assertEqual([call.args[0] for call in self.socket.call_args_list],
                             [("127.0.0.1", 19210), ("127.0.0.1", 19211)])
            req = tcp.sendall.call_args.args[0]
            self.assertTrue(req.startswith(b"GET /peer/healthz HTTP/1.1"))
            self.assertNotIn(b"Cookie", req)
            self.assertNotIn(b"Authorization", req)
        self.server.peer_server.server_address = ("10.1.1.5", 19211)
        self.socket.side_effect = [reply("avalon-relaydesk")]
        self.assertEqual(self.request(True)["network"]["peer"]["status"], "non_loopback")

    def test_permissions_verbs_and_request_fields_fail_before_probing(self):
        for attr, value, actor, verb, data, query, status in [
                ("worker_only", True, "owner", "POST", {}, "", 403),
                ("authority", "private-mobile", "owner", "POST", {}, "", 403),
                ("worker_only", False, "member", "POST", {}, "", 403),
                ("worker_only", False, "owner", "GET", {}, "", 405),
                ("worker_only", False, "owner", "POST", {"url": "http://127.0.0.1"}, "", 400),
                ("worker_only", False, "owner", "POST", [], "", 400),
                ("worker_only", False, "owner", "POST", {}, "url=invalid", 400)]:
            with patch.object(self.server, attr, value, create=True), self.assertRaises(Fault) as error:
                links.handle(self.server, actor, verb, "/api/connections/verify", data, query)
            self.assertEqual(error.exception.status, status)
        self.server.store.check_access.side_effect = Fault(403, "forbidden")
        with self.assertRaises(Fault):
            self.request(True)
        self.server.node_federation.list_nodes.assert_not_called()
        self.socket.assert_not_called()
