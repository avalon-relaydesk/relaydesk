from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import zipfile

from desk.invitation import cloud_message, create, grant_row, join, read_invite
from desk.pair import PairRelay, configure, issue, package
from desk.pair_registry import Registry
from desk.store import Fault


@unittest.skipIf(os.name == "nt", "POSIX fcntl relay enrollment fixture runs on Linux")
class InvitationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "relay"
        self.worker = self.root / "worker"
        self.worker.mkdir()
        self.port = 12834
        if self._testMethodName.startswith("test_join_"):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                self.port = s.getsockname()[1]
        configure(self.state, "127.0.0.1", "127.0.0.1/32", self.port)
        self.registry = Registry(self.state / "pairing")
        bundle = self.root / "worker.zip"
        package(self.state, bundle)
        with zipfile.ZipFile(bundle) as archive:
            self.assertIn("desk/invitation.py", archive.namelist())
            self.assertFalse(any(".relay-invite." in name for name in archive.namelist()))
            archive.extractall(self.worker)

    def issued(self, actor):
        with closing(sqlite3.connect(self.registry.path)) as db:
            return db.execute("SELECT COUNT(*) FROM audit WHERE actor=? AND operation LIKE 'issue%'", (actor,)).fetchone()[0]

    def test_pack_existing_code_and_refresh_only_expired_pending_grant(self):
        code = issue(self.state, "codex-peer", follow_owner=True)
        folder = self.state / "pairing/invitations"
        folder.mkdir(mode=0o700)
        (folder / "codex-peer.txt").write_text(code)
        row = grant_row(self.state, "codex-peer")
        path = create(self.state, "codex-peer", "codex")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        data = read_invite(path)
        self.assertEqual((data["policy"], data["code"]), ("follow-owner", code))
        self.assertEqual(path, create(self.state, "codex-peer", "codex"))
        self.assertEqual(self.issued("codex-peer"), 1)
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            db.execute("UPDATE grants SET code_until=0 WHERE actor='codex-peer'")
        renewed = read_invite(create(self.state, "codex-peer", "codex"))
        self.assertNotEqual(code, renewed["code"])
        after = grant_row(self.state, "codex-peer")
        for name in ("thread", "scope", "task", "follow_after"):
            self.assertEqual(row[name], after[name])
        self.assertEqual(self.issued("codex-peer"), 2)
        self.assertEqual(read_invite(path), data)  # A new file leaves a previously delivered attachment intact.
        with self.assertRaises(Fault):
            self.registry.exchange({"device":secrets.token_urlsafe(32), "access":secrets.token_urlsafe(32), "code":code}, True)

    def test_cannot_replace_active_device_or_silently_change_existing_policy(self):
        issue(self.state, "reader")
        with self.assertRaisesRegex(ValueError, "明文"):
            create(self.state, "reader", "codex")
        with self.assertRaisesRegex(ValueError, "单任务"):
            create(self.state, "reader", "codex", follow=True)
        data = read_invite(create(self.state, "reader", "codex", replace_code=True))
        active = {"device":secrets.token_urlsafe(32), "access":secrets.token_urlsafe(32), "code":data["code"]}
        self.registry.exchange(active, True)
        before = dict(grant_row(self.state, "reader"))
        with self.assertRaises(ValueError):
            create(self.state, "reader", "mailbox", replace_code=True)
        with self.assertRaises(ValueError):
            cloud_message(self.state, "reader")
        self.assertEqual(dict(grant_row(self.state, "reader")), before)
        self.registry.revoke("reader")
        with self.assertRaises(ValueError):
            create(self.state, "reader", "codex")

    def test_cloud_note_reads_active_relation_only_and_restricts_page(self):
        data = read_invite(create(self.state, "dot", "mailbox", follow=True))
        self.registry.exchange({"device":secrets.token_urlsafe(32), "access":secrets.token_urlsafe(32), "code":data["code"]}, True)
        before = dict(grant_row(self.state, "dot"))
        good = "https://chatgpt.com/space/page_" + "a" * 32
        self.assertIn(good, cloud_message(self.state, "dot", good))
        self.assertIn("inbox", cloud_message(self.state, "dot"))
        for url in (good + "?code=abc", good.replace("chatgpt.com", "host.example"), "https://chatgpt.com/"):
            with self.assertRaises(ValueError):
                cloud_message(self.state, "dot", url)
        self.assertEqual(dict(grant_row(self.state, "dot")), before)
        self.assertEqual(self.issued("dot"), 1)

    def test_pin_origin_expiry_and_directory_before_redemption(self):
        path = create(self.state, "reader", "codex")
        home = self.root / "member"
        data = read_invite(path)
        changes = ({"url":"https://127.0.0.1:13333"}, {"ca_sha256":"0"*64}, {"until":0},
                   {"url":"https://127.0.0.1:12345/path"}, {"actor":"../foreign"}, {"extra":"command"})
        with mock.patch("desk.invitation.serve_device") as serve:
            for override in changes:
                other = self.root / "altered.json"
                other.write_text(json.dumps(data | override))
                with self.assertRaises(ValueError):
                    join(other, self.worker, home)
                self.assertFalse(home.exists())
            home.mkdir(mode=0o700)
            unrelated = home / "my-notes.txt"
            unrelated.write_text("keep")
            with self.assertRaisesRegex(ValueError, "专属目录"):
                join(path, self.worker, home)
            self.assertEqual(list(home.iterdir()), [unrelated])
            with self.assertRaisesRegex(ValueError, "接入包分开"):
                join(path, self.worker, self.worker / "credentials")
            serve.assert_not_called()
        self.assertEqual(grant_row(self.state, "reader")["device_hash"], None)

    def test_join_using_only_file_from_verified_package(self):
        path = create(self.state, "reader", "fixture")
        home = self.root / "data" / "RelayDesk" / "reader"
        cmd = [sys.executable, "-m", "desk.invitation", "join", str(path)]
        with PairRelay(self.state) as relay:
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            thread.start()
            try:
                for attempt in range(2):
                    completed = subprocess.run(cmd, cwd=self.worker, stdin=subprocess.DEVNULL,
                        env=dict(os.environ, XDG_STATE_HOME=str(self.root / "locks"), XDG_DATA_HOME=str(self.root / "data")),
                        capture_output=True,
                        encoding="utf-8", timeout=18)
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    self.assertEqual(json.loads(completed.stdout)["status"], "succeeded")
                    self.assertNotIn(read_invite(path)["code"], completed.stdout + completed.stderr)
                    if attempt == 0:
                        path.write_text(json.dumps(read_invite(path) | {"until":int(time.time()) - 1}))
                self.assertEqual(self.issued("reader"), 1)
                with closing(sqlite3.connect(self.registry.path)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM audit WHERE operation='paired'").fetchone()[0], 1)
                foreign = create(self.state, "other", "fixture")
                with self.assertRaisesRegex(ValueError, "其他成员"):
                    join(foreign, self.worker, home)
                self.assertIsNone(grant_row(self.state, "other")["device_hash"])
            finally:
                relay.shutdown()
                thread.join()

    def test_join_with_follow_owner_receives_later_task_without_another_invitation(self):
        # 云端成员 exists in the isolated fixture roster. Only this temporary device can redeem its grant.
        path = create(self.state, "guest", "fixture", follow=True)
        with PairRelay(self.state) as relay:
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            thread.start()
            cmd = [sys.executable, "-m", "desk.invitation", "join", str(path)]
            env = dict(os.environ, XDG_DATA_HOME=str(self.root / "data"), XDG_STATE_HOME=str(self.root / "locks"))
            watcher = subprocess.Popen(cmd, cwd=self.worker, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                grant = grant_row(self.state, "guest")
                endpoint = "/api/threads/" + grant["thread"]
                task = relay.store.handle("owner", "POST", endpoint + "/tasks", dict(key="invitation-test-next",
                    target="guest", goal="读取测试项目版本", hint="relay-sample", context="只读版本核验",
                    version="test", action="inspect", acceptance="返回版本及校验摘要"))
                deadline = time.monotonic() + 18
                status = None
                while time.monotonic() < deadline and status != "succeeded" and watcher.poll() is None:
                    view = relay.store.handle("owner", "GET", endpoint, {})
                    status = next(t["status"] for t in view["tasks"] if t["id"] == task["id"])
                    time.sleep(.1)
                self.assertEqual(status, "succeeded")
                self.assertEqual(self.issued("guest"), 1)
            finally:
                if watcher.poll() is None:
                    watcher.terminate()
                watcher.wait(timeout=6)
                relay.shutdown()
                thread.join()
