"""Offline origin round trips with simulated native Pages and desktop journal records."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from desk import pages_origin as origin
from tests.test_pages_bridge import Pages


class OriginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.api = Pages()
        self.sid = str(uuid.uuid4())
        self.label = "OPS-001"
        self.path = self.root / "sessions/2026/01/01" / ("rollout-test-" + self.sid + ".jsonl")
        self.path.parent.mkdir(parents=True)
        self.append(dict(type="session_meta", payload=dict(id=self.sid, cwd=str(Path.cwd()))))
        env = patch.dict(os.environ, CODEX_HOME=str(self.root), CODEX_THREAD_ID=self.sid,
                         AVALON_ENABLE_EXPERIMENTAL_BRIDGES="1")
        env.start()
        self.addCleanup(env.stop)
        # Only temp fixtures. Windows ACL integration is covered by the mailbox tests.
        if os.name == "nt":
            acl = patch("desk.windows_acl.private_directory", lambda path: path.mkdir(parents=True, exist_ok=True))
            acl.start()
            self.addCleanup(acl.stop)

    def append(self, record):
        with self.path.open("a", encoding="utf8") as f:
            print(json.dumps(record), file=f)

    def output(self, item, role="custom_tool_call_output"):
        self.append(dict(type="response_item", timestamp=origin.proof.stamp(), payload=dict(
            type=role, call_id="call_example", output=[{"type": "input_text", "text": json.dumps(item)}])))

    def invoke(self, action, **more):
        pages = self.api
        args = dict(page_id=pages.page)
        data = dict(page=pages.page, owner=pages.owner, block=pages.block, prompt=self.label + " sample",
                    get_page_sharing=pages.call("get_page_sharing", args),
                    read_page=pages.call("read_page", dict(args, block_ids=[pages.block])),
                    list_page_comments=origin.bridge.snapshot(pages, pages.target))
        return origin.run(self.root / "private", "reviewer", self.label, action, data | more)

    def post(self, body):
        api = self.api
        api.call("manage_page_comment", dict(page_id=api.page, block_id=api.block, action="add", body=body))
        api.records[-1]["messages"][0]["conversation_id"] = self.sid

    def pin(self):
        self.api.reply(self.label + "｜accepted\nsecond line", kind="o")
        message = self.api.records[-1]["messages"][-1]["id"]
        review = self.invoke("collect", message=message)["review"]
        with self.assertRaises(ValueError):
            self.invoke("collect", message=message, confirmed_review="wrong")
        return self.invoke("collect", message=message, confirmed_review=review)

    def test_one_post_exact_body_and_independent_transcript_receipt(self):
        first = self.invoke("prepare")
        self.assertEqual(first["status"], "post-once")
        self.assertEqual(self.invoke("prepare"), {"status": "check-existing"})
        self.assertEqual(self.invoke("collect")["status"], "awaiting-publication-confirmation")
        self.post(first["body"])
        self.assertEqual(self.invoke("collect")["status"], "source-review-required")
        self.assertEqual(self.pin()["status"], "mailbox-received")
        with self.assertRaises(ValueError):
            self.invoke("ack")
        item = self.invoke("read")
        self.assertEqual(item["body"], self.api.records[0]["messages"][1]["body"])
        self.output(item, "message")
        self.output(dict(item, body="notification"))
        self.output(dict(item, receipt="old"))
        self.assertEqual(self.invoke("ack")["status"], "awaiting-transcript")
        self.output(item)
        ack = self.invoke("ack")
        self.assertEqual(ack["status"], "origin-received")
        self.assertEqual(self.invoke("read"), ack)
        self.assertEqual(self.invoke("collect")["received"], ack["received"])
        self.assertEqual(self.api.actions, ["add"])

    def test_legacy_recovery_then_pinned_new_request(self):
        marker = uuid.uuid4().hex
        self.post(origin.bridge.question_body(dict(prompt=self.label + " sample", challenge="unused"), marker))
        record = self.api.records[-1]
        args = dict(marker=marker, comment=record["id"], anchor=record["messages"][0]["id"])
        with self.assertRaises(ValueError):
            self.invoke("recover", **dict(args, anchor="wrong"))
        self.invoke("recover", **args)
        self.assertTrue(self.pin()["recovered"])
        self.label = "OPS-002"
        self.post(self.invoke("prepare")["body"])
        self.assertEqual(self.invoke("collect")["status"], "bound")
        self.api.reply(self.label + "｜spoof", kind="o")
        self.api.records[-1]["messages"][-1]["conversation_id"] = "other"
        self.assertEqual(self.invoke("collect")["status"], "bound")
        self.api.reply(self.label + "｜accepted", kind="o")
        self.assertEqual(self.invoke("collect")["status"], "mailbox-received")
        self.api.reply(self.label + "｜another", kind="o")
        with self.assertRaises(ValueError):
            self.invoke("collect")

    def test_wrong_sender_host_session_and_incomplete_capture(self):
        self.post(self.invoke("prepare")["body"])
        msg = self.api.records[0]["messages"][0]
        msg["conversation_id"] = "another_sender"
        with self.assertRaises(ValueError):
            self.invoke("collect")
        msg["conversation_id"] = self.sid
        with patch("desk.pages_origin.socket.gethostname", return_value="different"):
            with self.assertRaises(ValueError):
                self.invoke("collect")
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid.uuid4())):
            with self.assertRaises(ValueError):
                self.invoke("read")
        with self.assertRaises(ValueError):
            self.invoke("collect", list_page_comments={"truncated": True})
        self.api.share["shares"].append({"role": "reader"})
        with self.assertRaises(ValueError):
            self.invoke("collect")
        with patch.dict(os.environ, AVALON_ENABLE_EXPERIMENTAL_BRIDGES="0"):
            with self.assertRaises(ValueError):
                self.invoke("status")

    def test_edited_reply_and_tampered_mailbox(self):
        self.post(self.invoke("prepare")["body"])
        self.pin()
        self.api.records[-1]["messages"][-1]["editedAt"] = "changed"
        with self.assertRaises(ValueError):
            self.invoke("collect")
        reply, = (self.root / "private/mailbox/replies").glob("*.json")
        reply.write_text("{}", encoding="utf8")
        with self.assertRaises(ValueError):
            self.invoke("read")
        self.assertIsNone(self.invoke("status")["opened"])
