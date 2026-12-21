"""Linux event and CLI integration. All inputs are disposable and local."""
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone

from desk.cloud_worker import prepare_mailbox, publish_once


@unittest.skipUnless(sys.platform == "linux", "Linux inotify")
class LinuxMailbox(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.box = prepare_mailbox(Path(temp.name) / "box", "sample")
        self.cmd = [sys.executable, "-I", "-B", str(Path(__file__).resolve().parents[1] / "avalon.py")]
        self.opts = ["--actor", "sample", "--mailbox", str(self.box)]
        self.task = str(uuid.uuid4())
        self.item = dict(v=1, actor="sample", task=self.task, thread=str(uuid.uuid4()),
                         challenge=secrets.token_urlsafe(32), stage="ask", prompt="Hello",
                         expires_at=(datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat())

    def call(self, *args, data="", code=0):
        p = subprocess.run([*self.cmd, *args], input=data, text=True, capture_output=True, timeout=12)
        self.assertEqual(p.returncode, code, p.stderr[:200])
        self.assertNotIn(self.item["challenge"], p.stdout)
        return json.loads(p.stdout)

    def test_roundtrip(self):
        self.assertEqual(self.call("self-test")["reply"], "verified")
        sample = secrets.token_hex(8)
        p = subprocess.run([*self.cmd, "self-test", "--stdio"], input=sample + "\n", text=True,
                           capture_output=True, check=True, timeout=10)
        ready, answer = map(json.loads, p.stdout.splitlines())
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(answer["echo"], sample)
        self.assertEqual(answer["mode"], "synthetic")
        bad = subprocess.run([*self.cmd, "self-test", "--stdio"], input="bad input\n", text=True,
                             capture_output=True, timeout=10)
        self.assertEqual(bad.returncode, 1)

    def test_backlog_and_reply(self):
        publish_once(self.box / "requests" / (self.task + ".json"), self.item)
        data = self.call("wait", *self.opts)
        self.assertEqual(data, {"status": "pending", "tasks": [self.task]})
        args = [*self.opts, "--task", self.task]
        ref = self.call("read", *args)["ref"]
        self.call("reply", *args, "--ref", "incorrect", data="hello", code=1)
        self.assertEqual(self.call("reply", *args, "--ref", ref, data="OK")["status"], "submitted")
        self.assertEqual(self.call("reply", *args, "--ref", ref, data="OK")["status"], "already-submitted")
        self.call("reply", *args, "--ref", ref, data="different", code=1)
        self.assertEqual(self.call("wait", *self.opts, "--timeout", "1", code=2)["status"], "timeout")

    def test_rejects_wrong_member_and_shared_folder(self):
        self.call("wait", "--actor", "other", "--mailbox", str(self.box), code=1)
        (self.box / "requests").chmod(0o755)
        self.call("wait", *self.opts, code=1)

    def test_empty_and_replaced_directory(self):
        import avalon
        box = avalon.Mailbox(self.box, "sample")
        with avalon.events(box.requests) as watch:
            box.requests.rename(self.box / "old")
            box.requests.mkdir(mode=0o700)
            with self.assertRaises(ValueError):
                avalon.arrival(box, watch, 1)
