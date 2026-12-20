import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from desk import handoff_desktop, owner_chat


class HandoffDesktopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.args = SimpleNamespace(actor="backend", sender="codex-peer", post=str(uuid4()), state=Path(tmp.name))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE deliveries(actor,sender,post,message,local_route,
                            ack_message,claimed_at,accepted_at)""")
        self.session = str(uuid4())
        with owner_chat.journal(self.args.state) as bindings:
            bindings.execute("INSERT INTO bindings VALUES(?,?,?,?)",
                             (owner_chat.digest(["owner-chat", self.session]), self.args.post, 8765, 0))
        bindings.close()

    def message(self, session, acknowledged=True):
        route = {"status": "selected", "post": self.args.post, "session": session,
                 "project_dir": str(self.args.state)}
        with self.db:
            self.db.execute("INSERT INTO deliveries VALUES(?,?,?,?,?,?,NULL,1)",
                            (self.args.actor, self.args.sender, self.args.post, str(uuid4()),
                             json.dumps(route), str(uuid4()) if acknowledged else None))

    def test_wait_for_login_open_only_bound_chat_once(self):
        self.message(str(uuid4()))
        self.message(self.session, acknowledged=False)
        self.message(self.session)
        self.message(self.session)
        with patch.object(handoff_desktop, "graphical_launcher", return_value=None):
            handoff_desktop.open_pending(self.db, self.args)
        with patch.object(handoff_desktop, "graphical_launcher", return_value=["gio", "open"]), \
                patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0)) as launch:
            handoff_desktop.open_pending(self.db, self.args)
            handoff_desktop.open_pending(self.db, self.args)
            launch.assert_called_once_with(["gio", "open", "codex://threads/" + self.session],
                                           capture_output=True, timeout=12)
        self.assertEqual(self.db.execute("SELECT count(*) FROM desktop_open").fetchone()[0], 2)

    def test_retry_after_known_os_rejection(self):
        self.message(self.session)
        with patch.object(handoff_desktop, "graphical_launcher", return_value=["gio", "open"]), \
                patch.object(subprocess, "run", side_effect=[SimpleNamespace(returncode=1),
                                                             SimpleNamespace(returncode=0)]) as launch, \
                patch.object(handoff_desktop.time, "time", side_effect=[100, 101, 161]):
            for _ in range(3):
                handoff_desktop.open_pending(self.db, self.args)
        self.assertEqual(launch.call_count, 2)
        self.assertEqual(self.db.execute("SELECT state FROM desktop_open").fetchone()[0], "requested")

    def test_native_wakes_retry_busy_deduplicate_and_do_not_replay_unknown(self):
        self.message(self.session)
        self.message(str(uuid4()))
        self.message(self.session, acknowledged=False)
        with patch("desk.native_wake.dispatch", side_effect=["busy", "queued", "unknown"]) as dispatch:
            handoff_desktop.wake_pending(self.db, self.args)
            handoff_desktop.wake_pending(self.db, self.args)
            self.assertEqual(dispatch.call_count, 1)
            self.db.execute("UPDATE native_wakes SET due=0")
            self.db.commit()
            handoff_desktop.wake_pending(self.db, self.args)
            self.message(self.session)
            handoff_desktop.wake_pending(self.db, self.args)
            self.db.execute("UPDATE native_wakes SET due=0")
            self.db.commit()
            handoff_desktop.wake_pending(self.db, self.args)
            self.assertEqual(dispatch.call_count, 3)
            cwd, session, message = dispatch.call_args.args
            self.assertEqual(cwd, str(self.args.state))
            self.assertEqual(session, self.session)
            self.assertEqual(dispatch.call_args.kwargs, dict(kind="handoff", actor="backend", sender="codex-peer",
                                                             post=self.args.post))
            self.assertEqual(self.db.execute("SELECT state FROM native_wakes WHERE message=?", (message,)).fetchone()[0],
                             "unknown")
