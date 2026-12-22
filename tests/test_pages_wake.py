"""Isolated desktop wake tests. No network, user mailbox, native chat or model."""
from contextlib import nullcontext
import os
import unittest
import uuid
from unittest.mock import patch

from desk import pages_wake as wake, pages_workbench as workbench
from tests import test_pages_origin as fixtures


class WakeTests(unittest.TestCase):
    def setUp(self):
        self.f = f = fixtures.OriginTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.root = f.root / "private"
        self.first = f.label
        self.notify = self.enterContext(patch.object(wake.native_wake, "dispatch", return_value="queued"))
        f.post(f.invoke("prepare")["body"])
        f.pin()
        with self.assertRaises(ValueError):
            self.configure("enable")
        f.output(f.invoke("read"))
        f.invoke("ack")
        self.assertFalse(self.configure("status")["enabled"])
        self.assertTrue(self.configure("enable")["enabled"])
        f.label = "OPS-002"
        f.post(f.invoke("prepare")["body"])
        f.invoke("collect")
        self.event("task_complete")

    def event(self, kind):
        self.f.append(dict(type="event_msg", payload=dict(type=kind)))

    def configure(self, mode, key=None):
        return wake.configure(self.root, "reviewer", key or self.first, mode)

    def check(self):
        check = dict(action="check", key=self.f.label)
        self.assertEqual(workbench.execute(self.root, check, lambda: nullcontext(self.f.api))["status"], "checked")
        return wake.after_check(self.root, self.f.label)

    def reply(self, remote=None, owner=None):
        self.f.api.reply(self.f.label + "｜private remote text", kind="o", owner=owner)
        m = self.f.api.records[-1]["messages"][-1]
        if remote:
            m["conversation_id"] = remote
        return m

    def test_verified_reply_one_hint_and_independent_ack(self):
        self.check()
        self.notify.assert_not_called()
        self.reply()
        self.assertEqual(self.check(), "queued")
        self.check()
        self.notify.assert_called_once()
        self.assertEqual(self.notify.call_args.args[1], self.f.sid)
        self.assertEqual(self.notify.call_args.kwargs["kind"], "pages-inbox")
        self.assertNotIn("private remote text", str(self.notify.call_args))
        self.assertFalse(self.f.invoke("status")["opened"])
        self.assertEqual(self.configure("status", self.f.label)["last"]["state"], "queued")
        self.f.output(self.f.invoke("read"))
        self.assertEqual(self.f.invoke("ack")["confirmed"], 1)
        self.check()
        self.notify.assert_called_once()

    def test_rotated_source_only_asks_for_review(self):
        msg = self.reply("rotated")
        self.assertEqual(self.check(), "queued")
        self.assertEqual(self.notify.call_args.kwargs["kind"], "pages-review")
        self.assertEqual(self.f.invoke("status")["status"], "bound")
        self.assertTrue(wake.origin.desktop_inbox(self.root, self.f.label)["items"][0]["review"])
        review = self.f.invoke("collect", review_peer=msg["id"])["review"]
        self.f.invoke("collect", approve_once=review)
        self.check()
        self.notify.assert_called_once()

    def test_no_foreign_or_ambiguous_source(self):
        self.reply(owner="unrelated")
        self.check()
        self.reply("first")
        self.reply("second")
        self.check()
        self.notify.assert_not_called()

    def test_no_replay_disabled_or_wrong_session(self):
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid.uuid4())):
            with self.assertRaises(ValueError):
                self.configure("enable")
        self.assertFalse(self.configure("disable")["enabled"])
        self.reply()
        self.check()
        self.configure("enable")
        self.check()
        self.notify.assert_not_called()

    def test_abort_active_or_incomplete_is_not_idle(self):
        self.reply()
        for name in ("task_started", "turn_aborted", "user_message"):
            self.event(name)
            self.check()
        self.event("task_complete")
        with self.f.path.open("ab") as out:
            out.write(b'{"payload":')
        self.check()
        self.notify.assert_not_called()

    def test_read_and_unacknowledged_reply_is_not_dispatched(self):
        self.reply()
        self.f.invoke("collect")
        self.f.invoke("read")
        self.check()
        self.notify.assert_not_called()

    def test_uncertain_submission_is_never_retried(self):
        self.reply()
        self.notify.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.check()
        self.check()
        self.notify.assert_called_once()
        self.assertEqual(self.configure("status", self.f.label)["last"]["state"], "reserved")

    def test_fixed_native_message_validates_identifiers(self):
        create = wake.native_wake.receipt_prompt
        self.assertIn("不能自动核准", create("pages-review", str(uuid.uuid4()), "OPS-123", "reviewer", None))
        for key in ("a;cmd", "op\nbad", "OPS-001 -x"):
            with self.assertRaises(ValueError):
                create("pages-inbox", str(uuid.uuid4()), key, "reviewer", None)
