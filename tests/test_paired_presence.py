from contextlib import ExitStack, closing
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import tempfile
import threading
import time
import unittest

from desk.pair import PairRelay, configure, issue
from desk.pair_registry import RECENT_CONTACT_SECONDS, registered
from desk.server import Relay
from desk.worker import Client, RemoteError


class PairedPresenceTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX fcntl PairRelay enrollment fixture runs on Linux")
    def test_owner_observes_only_successful_polls_in_current_admission(self):
        with ExitStack() as stack:
            state = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "relay"
            with socket.socket() as port:
                port.bind(("127.0.0.1", 0))
                pair_port = port.getsockname()[1]
            configure(state, "127.0.0.1", "127.0.0.1/32", pair_port)
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
            pair = stack.enter_context(PairRelay(state))
            for server in (relay, pair):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                stack.callback(thread.join)
                stack.callback(server.shutdown)
            owner = Client(f"http://127.0.0.1:{relay.server_port}", (state / "tokens/owner").read_text().strip())
            endpoint = f"https://127.0.0.1:{pair_port}"
            ca = state / "pairing/pickup/ca.pem"
            actor = "desk-test"
            code = issue(state, actor, follow_owner=True)

            def member():
                return next(row for row in owner.call("/api/me")["members"] if row["id"] == actor)

            self.assertEqual(member()["pairing_status"], "pending")
            bootstrap = Client(endpoint, "", ca)
            secret = secrets.token_urlsafe(32)
            bootstrap.call("/api/pair/join", {"code": code, "access": secret, "device": secrets.token_urlsafe(32)})
            self.assertFalse(member()["recent"])
            client = Client(endpoint, secret, ca)
            with self.assertRaises(RemoteError):
                Client(endpoint, secrets.token_urlsafe(32), ca).call("/api/me")
            with self.assertRaises(RemoteError):
                client.call("/api/pair/next", {"task": "invalid"})
            self.assertIsNone(member()["last_seen"])

            client.call("/api/me")
            first = member()
            self.assertTrue(first["recent"])
            client.call("/api/pair/next", {})
            self.assertEqual(member()["last_seen"], first["last_seen"])
            stale = time.time() - RECENT_CONTACT_SECONDS - 1
            with closing(sqlite3.connect(pair.registry.path)) as db, db:
                db.execute("UPDATE grants SET last_seen=? WHERE actor=?", (stale, actor))
            self.assertFalse(member()["recent"])
            client.call("/api/pair/next", {})
            self.assertTrue(member()["recent"])

            previous = pair.registry.bound(secret)
            pair.registry.revoke(actor)
            with self.assertRaises(RemoteError):
                client.call("/api/me")
            self.assertFalse(member()["recent"])
            pair.registry.issue(actor, previous["scope"], previous["thread"], previous["task"])
            # A slow poll held the old grant when the owner enrolled the same name again.
            pair.registry.record_poll({**previous, "last_seen": stale})
            current = member()
            self.assertEqual(current["pairing_status"], "pending")
            self.assertIsNone(current["last_seen"])
            self.assertFalse(current["recent"])

    def test_ui_can_read_registry_before_worker_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with closing(sqlite3.connect(path / "registry.sqlite")) as db, db:
                db.execute("""CREATE TABLE grants(actor, scope, thread, task, device_until, code_until,
                    code_hash, device_hash, revoked)""")
                db.execute("INSERT INTO grants VALUES('old','demo','post','task',?,0,NULL,'hash',0)",
                           (time.time() + 3600,))
            member = registered(path)["old"]
            self.assertEqual(member["pairing_status"], "paired")
            self.assertIsNone(member["last_seen"])
            self.assertFalse(member["recent"])
