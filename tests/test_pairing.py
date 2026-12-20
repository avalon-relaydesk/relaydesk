from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
import subprocess
import sys
from pathlib import Path
import secrets
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import zipfile

from desk.pair import PairRelay, assign, configure, issue, package
from desk.pair_client import connect, private_directory, self_check
from desk.pair_registry import Registry
from desk.store import Fault
from desk.worker import Client, RemoteError


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.reg = Registry(Path(temp.name))
        self.key = {"device": secrets.token_urlsafe(32), "access": secrets.token_urlsafe(32)}
        self.code = self.reg.issue("test-reader", "demo", "post", "task")

    def test_one_code_one_device_with_concurrent_claims(self):
        def attempt(_):
            try:
                return self.reg.exchange(self.key | {"code": self.code}, True)["task"]
            except Fault as exc:
                return exc.status
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(attempt, range(2)), ["task", 401])
        self.assertEqual(self.reg.bound(self.key["access"])["actor"], "test-reader")
        with self.assertRaises(Fault):
            self.reg.issue("test-reader", "demo", "post", "task")
        self.reg.revoke("test-reader")
        for check in (lambda: self.reg.bound(self.key["access"]), lambda: self.reg.exchange(self.key, False)):
            with self.assertRaises(Fault) as denied:
                check()
            self.assertEqual(denied.exception.status, 401)

    def test_expiration_reissue_and_rotation(self):
        with closing(sqlite3.connect(self.reg.path)) as db, db:
            db.execute("UPDATE grants SET code_until=0")
        with self.assertRaises(Fault):
            self.reg.exchange(self.key | {"code": self.code}, True)
        replacement = self.reg.issue("test-reader", "demo", "post", "task")
        self.reg.exchange(self.key | {"code": replacement}, True)
        with closing(sqlite3.connect(self.reg.path)) as db, db:
            db.execute("UPDATE grants SET access_until=0")
        with self.assertRaises(Fault):
            self.reg.bound(self.key["access"])
        new = self.key | {"access": secrets.token_urlsafe(32)}
        self.reg.exchange(new, False)
        with self.assertRaises(Fault):
            self.reg.bound(self.key["access"])
        self.assertGreater(self.reg.bound(new["access"])["access_until"], time.time())
        with closing(sqlite3.connect(self.reg.path)) as db, db:
            db.execute("UPDATE grants SET device_until=0")
        with self.assertRaises(Fault):
            self.reg.exchange(new, False)

    def test_pending_invitation_rotation_preserves_only_continuous_follow_authority(self):
        code = self.reg.issue("reader", "demo", "thread", "bootstrap", 11)
        replacement = self.reg.issue("reader", "demo", "thread", "bootstrap", 19)
        with self.assertRaises(Fault):
            self.reg.exchange(self.key | {"code": code}, True)
        self.reg.exchange(self.key | {"code": replacement}, True)
        self.assertEqual(self.reg.bound(self.key["access"])["follow_after"], 11)
        self.reg.revoke("reader")
        fresh = self.reg.issue("reader", "demo", "thread", "bootstrap", 31)
        self.reg.exchange(self.key | {"code": fresh}, True)
        self.assertEqual(self.reg.bound(self.key["access"])["follow_after"], 31)


@unittest.skipIf(os.name == "nt", "The private relay host runs Linux")
class HttpsPairTests(unittest.TestCase):
    def test_two_independent_members_use_common_package(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # Test only: the kernel chooses a free loopback port before we sign its address.
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            state, bundle, install = root / "relay", root / "bundle.zip", root / "client"
            configure(state, "127.0.0.1", "127.0.0.1/32", port)
            package(state, bundle)
            with zipfile.ZipFile(bundle) as z:
                self.assertFalse(any(name.endswith((".sqlite", ".key", ".token")) for name in z.namelist()))
                z.extractall(install)
            with self.assertRaises(ValueError):
                issue(state, "backend")
            with self.assertRaises(ValueError):
                issue(state, "owner")
            with PairRelay(state) as relay:
                thread = threading.Thread(target=relay.serve_forever, daemon=True)
                thread.start()
                try:
                    results = []
                    for actor in ("test-reader", "guest"):
                        home = root / actor
                        private_directory(home)
                        code = issue(state, actor)
                        entry = [sys.executable, "-m", "desk.pair_client", "join", "--home", str(home)]
                        # A noninteractive stdin substitutes for typing the secret; keep stderr private.
                        with subprocess.Popen(entry, cwd=install, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, text=True, start_new_session=True,
                                              env=dict(os.environ, XDG_STATE_HOME=str(root / "locks"))) as process:
                            output, _ = process.communicate(code + "\n", timeout=25)
                            self.assertEqual(process.returncode, 0)
                        evidence = json.loads(output)
                        self.assertEqual(evidence["agent"], actor)
                        if os.environ.get("RELAY_PAIR_EVIDENCE") == "1":
                            print(json.dumps(evidence))
                        client, grant = connect(install, home, None)
                        final = self_check(client, grant)
                        self.assertEqual(final["status"], "succeeded")
                        results.append((client, grant))
                    client, alice = results[0]
                    bob = results[1][1]
                    self.assertNotEqual(alice["task"], bob["task"])
                    for url in ("/api/threads/" + bob["thread"], "/api/tasks/" + bob["task"] + "/claim"):
                        with self.assertRaises(RemoteError) as caught:
                            client.call(url, {} if url.endswith("/claim") else None)
                        self.assertEqual(caught.exception.status, 403)
                    with self.assertRaises(RemoteError) as caught:
                        Client(client.url, (state / "tokens/owner").read_text().strip(), install / "ca.pem").call("/api/me")
                    self.assertEqual(caught.exception.status, 401)
                    with self.assertRaises(RemoteError):
                        Client(client.url, "", None).call("/healthz")
                    Registry(state / "pairing").revoke("test-reader")
                    with self.assertRaises(RemoteError) as caught:
                        client.call("/api/me")
                    self.assertEqual(caught.exception.status, 401)
                    # Restore the same member in place after owner revocation and fresh authorization.
                    fresh = issue(state, "test-reader")
                    restored, same = connect(install, root / "test-reader", lambda: fresh)
                    self.assertEqual(same["task"], alice["task"])
                    self.assertEqual(self_check(restored, same)["status"], "succeeded")
                    with self.assertRaises(RemoteError):
                        client.call("/api/me")
                    with self.assertRaises(Fault):
                        assign(state, "test-reader", bob["task"])
                    new_task = relay.store.handle("owner", "POST", "/api/threads/" + bob["thread"] + "/tasks",
                        dict(key="followup", target="guest", action="inspect", version="v2",
                             goal="读取测试项目版本", hint="relay-sample", acceptance="返回版本"))["id"]
                    assign(state, "guest", new_task)
                    with self.assertRaises(RemoteError):
                        results[1][0].call("/api/me")
                    new_client, followup = connect(install, root / "guest", None)
                    self.assertEqual(self_check(new_client, followup)["id"], new_task)
                    self.assertEqual(followup["device_until"], bob["device_until"])
                finally:
                    relay.shutdown()
                    thread.join()


if __name__ == "__main__":
    unittest.main()
