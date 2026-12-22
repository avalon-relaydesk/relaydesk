"""Offline origin round trips with simulated native Pages and desktop journal records."""
import json
from contextlib import closing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from desk import pages_origin as origin
from desk import pages_workbench as workbench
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

    def invoke(self, action, *, contact=None, **more):
        pages = self.api
        args = dict(page_id=pages.page)
        data = dict(page=pages.page, owner=pages.owner, block=pages.block, prompt=self.label + " sample",
                    get_page_sharing=pages.call("get_page_sharing", args),
                    read_page=pages.call("read_page", dict(args, block_ids=[pages.block])),
                    list_page_comments=origin.bridge.snapshot(pages, pages.target))
        return origin.run(self.root / "private", "reviewer", self.label, action, data | more, contact=contact)

    def test_local_inbox_is_private_chronological_and_does_not_acknowledge(self):
        root = self.root / "private"
        self.assertEqual(origin.desktop_inbox(root), {"items": []})
        self.assertFalse(root.exists())
        self.post(self.invoke("prepare")["body"])
        self.assertFalse(origin.desktop_inbox(root)["items"][0]["bound"])
        self.pin()
        self.api.reply("unrelated agent", kind="chatgpt")
        self.api.reply("sender follow-up " + self.sid, kind="chatgpt")
        self.api.records[0]["messages"][-1].update(conversation_id=self.sid, createdAt="2026-11-30T03:00:00Z")
        self.api.reply(self.label + "｜second answer", kind="o")
        self.invoke("collect", contact="Reviewer")
        self.invoke("collect")
        listing = origin.desktop_inbox(root)["items"][0]
        self.assertEqual((listing["contact"], listing["total"], listing["confirmed"]), ("Reviewer", 2, 0))
        self.assertNotIn("events", listing)
        detail = origin.desktop_inbox(root, self.label)["items"][0]
        self.assertEqual([m["side"] for m in detail["events"]], ["out", "in", "in", "out"])
        self.assertIn("second answer", detail["events"][2]["text"])
        self.assertNotIn(self.sid, json.dumps(detail))
        self.assertNotIn("unrelated agent", json.dumps(detail))
        self.assertFalse(self.invoke("status")["opened"])
        self.output(self.invoke("read"))
        self.invoke("ack")
        self.assertEqual(origin.desktop_inbox(root)["items"][0]["confirmed"], 1)
        self.assertEqual(origin.desktop_inbox(root, "MISSING"), {"items": []})
        reply, = (root / "mailbox/replies").glob("*.json")
        reply.write_text("{}", encoding="utf8")
        with self.assertRaises(ValueError):
            origin.desktop_inbox(root, self.label)

    def test_outbound_only_does_not_imply_receipt(self):
        self.post(self.invoke("prepare")["body"])
        self.pin()
        self.label = "OPS-002"
        self.post(self.invoke("prepare")["body"])
        self.invoke("collect")
        item = origin.desktop_inbox(self.root / "private", self.label)["items"][0]
        self.assertTrue(item["bound"])
        self.assertTrue(item["checked"])
        self.assertEqual((item["total"], item["confirmed"]), (0, 0))
        self.assertEqual(len(item["events"]), 1)

    def test_owner_participation_uses_original_thread_and_checks_for_ack(self):
        from contextlib import nullcontext
        self.post(self.invoke("prepare")["body"])
        self.pin()
        root = self.root / "private"
        form = dict(action="post", key=self.label, text="Please check the scope.", ref=uuid.uuid4().hex)
        check = dict(action="check", key=self.label)
        sent = []
        old = self.api.call
        def connector(name, args):
            if name != "manage_page_comment":
                return old(name, args)
            self.assertEqual(args["thread_id"], self.api.records[0]["id"])
            self.assertEqual(args["action"], "reply")
            sent.append(args["body"])
            self.api.reply(args["body"], kind="chatgpt")
            self.api.records[0]["messages"][-1].update(conversation_id="transport", createdAt="2026-11-30T03:00:00Z")
            raise origin.bridge.TransportError("lost provider response")
        def submit(data):
            return workbench.execute(root, data, lambda: nullcontext(self.api))
        self.api.call = connector
        with patch.dict(os.environ, CODEX_THREAD_ID=""):
            self.assertEqual(submit(form)["status"], "posted")
            self.assertEqual(submit(form)["status"], "posted")
            self.assertEqual(len(sent), 1)
            with self.assertRaises(ValueError):
                submit(dict(form, text="something else"))
            proof = origin.desktop_inbox(root, self.label)["items"][0]
            self.assertFalse(proof["confirmed"])
            self.assertEqual(proof["events"][-1]["side"], "owner")
            self.assertFalse(proof["events"][-1]["confirmed"])
            self.api.reply(self.label + "｜已收到指引 " + form["ref"][:12], kind="o")
            self.api.records[0]["messages"][-1]["createdAt"] = "2026-11-30T04:00:00Z"
            self.assertEqual(submit(check)["status"], "checked")
            self.assertTrue(origin.desktop_inbox(root, self.label)["items"][0]["events"][-2]["confirmed"])
        self.assertIsNone(self.invoke("status")["opened"])
        self.assertEqual(self.invoke("status")["total"], 2)

    def test_owner_cannot_change_target_force_receipt_or_send_to_shared_page(self):
        from contextlib import nullcontext
        self.post(self.invoke("prepare")["body"])
        self.pin()
        root = self.root / "private"
        request = dict(action="post", key=self.label, text="check the scope", ref=uuid.uuid4().hex)
        self.api.share["shares"] = [{"id": "other"}]
        for payload in (request, dict(request, thread_id="another"), dict(request, action="ack"),
                        dict(request, text="Bearer sk-forbidden"), dict(request, key="missing")):
            with self.assertRaises(ValueError):
                workbench.execute(root, payload, lambda: nullcontext(self.api))
        self.assertEqual(self.api.actions, ["add"])
        note = origin.desktop_inbox(root, self.label)["items"][0]["events"][-1]
        self.assertFalse(note["attempted"])
        self.assertIsNone(self.invoke("status")["opened"])

    @unittest.skipUnless(os.name == "nt", "Windows local event")
    def test_commit_signal_is_owner_only_and_is_not_a_read_receipt(self):
        import queue
        import threading
        from unittest.mock import Mock
        root = self.root / "private"
        self.post(self.invoke("prepare")["body"])
        self.assertEqual(self.invoke("collect")["status"], "source-review-required")
        stop = threading.Event()
        events = queue.Queue()
        bus = Mock()
        bus.publish.side_effect = lambda kind, body, **kw: events.put((kind, body, kw))
        listener = origin.watch_inbox(root, bus, stop)
        try:
            origin.notify_inbox(root)
            with self.assertRaises(queue.Empty):
                events.get(timeout=.15)
            self.pin()
            self.assertEqual(events.get(timeout=5), ("origin.arrived", {}, {"owner_only": True}))
            self.assertEqual(events.get(timeout=5), ("origin.transfer", {"direction": "out"}, {"owner_only": True}))
            self.assertEqual(events.get(timeout=5), ("origin.transfer", {"direction": "in"}, {"owner_only": True}))
            self.assertFalse(self.invoke("status")["opened"])
            self.output(self.invoke("read"))
            self.invoke("ack")
            self.assertEqual(events.get(timeout=5)[0], "origin.changed")
            self.invoke("collect")
            self.assertEqual(events.get(timeout=5)[0], "origin.changed")
            self.assertTrue(events.empty())
        finally:
            stop.set()
            origin.notify_inbox(root)
            listener.join(2)
        self.assertFalse(listener.is_alive())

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
        self.assertEqual(self.invoke("collect")["total"], 2)
        first = self.invoke("read")
        self.output(first)
        self.assertEqual(self.invoke("ack")["status"], "mailbox-received")
        another = self.invoke("read")
        self.assertEqual(another["body"], self.label + "｜another")
        self.assertNotEqual(first["receipt"], another["receipt"])
        self.output(first)
        self.assertEqual(self.invoke("ack")["status"], "awaiting-transcript")
        self.output(another)
        self.assertEqual(self.invoke("ack")["status"], "origin-received")
        self.assertEqual(self.invoke("collect")["confirmed"], 2)
        self.api.reply(self.label + "｜third", kind="o")
        self.assertEqual(self.invoke("collect")["status"], "mailbox-received")
        self.assertEqual(self.invoke("read")["body"], self.label + "｜third")

    def test_two_before_first_pull_and_reference_to_preceding_message(self):
        self.post(self.invoke("prepare")["body"])
        self.api.reply(self.label + "｜first", kind="o")
        messages = self.api.records[-1]["messages"]
        message = messages[1]["id"] = str(uuid.uuid4())
        self.api.reply(self.label + "｜reference " + message, kind="o")
        messages[2]["createdAt"] = "2026-11-30T02:00:02Z"
        messages[1], messages[2] = messages[2], messages[1]
        review = self.invoke("collect", message=message)["review"]
        result = self.invoke("collect", message=message, confirmed_review=review)
        self.assertEqual((result["total"], result["confirmed"]), (2, 0))
        self.assertEqual(self.invoke("collect")["total"], 2)
        item = self.invoke("read")
        self.assertEqual(item["body"], messages[2]["body"])
        self.output(item)
        self.assertEqual(self.invoke("ack")["confirmed"], 1)
        second = self.invoke("read")
        self.assertEqual(second["body"], messages[1]["body"])
        self.output(dict(second, receipt=item["receipt"]))
        self.assertEqual(self.invoke("ack")["confirmed"], 1)
        self.output(second)
        self.assertEqual(self.invoke("ack")["confirmed"], 2)
        self.assertEqual(self.invoke("read")["status"], "origin-received")
        messages[1]["body"] += "changed"
        with self.assertRaises(ValueError):
            self.invoke("collect")
        messages.pop(1)
        with self.assertRaises(ValueError):
            self.invoke("collect")

    def test_invalid_followup_rolls_back_batch_and_does_not_reopen(self):
        self.post(self.invoke("prepare")["body"])
        self.pin()
        self.output(self.invoke("read"))
        self.invoke("ack")
        self.api.reply(self.label + "｜valid", kind="o")
        self.api.reply(self.label + "｜bad", kind="o")
        messages = self.api.records[-1]["messages"]
        for body in ("OPS-002｜wrong", self.label + "｜" + str(uuid.uuid4()),
                     self.label + "｜Bearer test-private", self.label + "｜" + "x"*4000):
            messages[-1]["body"] = body
            with self.assertRaises(ValueError):
                self.invoke("collect")
            self.assertEqual(self.invoke("status")["total"], 1)
        messages[-1] = dict(messages[-2])
        with self.assertRaises(ValueError):
            self.invoke("collect")
        messages[-1]["id"] = uuid.uuid4().hex
        self.assertEqual(self.invoke("collect")["total"], 3)
        messages[-1]["editedAt"] = "edited"
        with self.assertRaises(ValueError):
            self.invoke("collect")

    def test_supplement_tampering_and_route_change(self):
        self.post(self.invoke("prepare")["body"])
        self.pin()
        self.api.reply(self.label + "｜extra", kind="o")
        self.invoke("collect")
        self.output(self.invoke("read"))
        self.invoke("ack")
        with patch("desk.pages_origin.socket.gethostname", return_value="different"):
            with self.assertRaises(ValueError):
                self.invoke("read")
        with closing(origin.sqlite3.connect(self.root / "private/proof/pages.sqlite")) as db, db:
            db.execute("UPDATE pages_origin_extra SET body=body || 'modified'")
        with self.assertRaises(ValueError):
            self.invoke("read")
        self.assertIsNone(self.invoke("status")["opened"])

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

    def test_explicit_peer_change_does_not_rebind_original_or_accept_spoofs(self):
        root = self.root / "private"
        self.post(self.invoke("prepare")["body"])
        self.pin()
        self.label = "OPS-002"
        self.post(self.invoke("prepare")["body"])
        self.api.reply(self.label + "｜reply", kind="o")
        msg = self.api.records[-1]["messages"][-1]
        msg["conversation_id"] = "verified-peer-two"
        self.assertEqual(self.invoke("collect")["status"], "bound")
        self.assertTrue(origin.desktop_inbox(root, self.label)["items"][0]["review"])
        digest = self.invoke("collect", review_peer=msg["id"])["review"]
        msg["body"] += "!"
        with self.assertRaises(ValueError):
            self.invoke("collect", approve_peer=digest)
        msg["body"] = msg["body"][:-1]
        self.assertEqual(self.invoke("collect", approve_peer=digest)["total"], 1)
        self.assertEqual(self.invoke("read")["body"], msg["body"])
        self.assertFalse(origin.desktop_inbox(root, self.label)["items"][0]["review"])
        self.label = "OPS-003"
        self.post(self.invoke("prepare")["body"])
        self.api.reply(self.label + "｜reply", kind="o")
        self.api.records[-1]["messages"][-1]["conversation_id"] = "verified-peer-two"
        self.assertEqual(self.invoke("collect")["total"], 1)
        self.assertEqual(len(origin.desktop_inbox(root)["items"]), 3)
        self.label = "OPS-001"
        self.assertEqual(self.invoke("collect")["total"], 1)
        self.label = "OPS-004"
        self.post(self.invoke("prepare")["body"])
        self.api.reply(self.label + "｜reply", kind="o")
        self.api.records[-1]["messages"][-1]["conversation_id"] = "other"
        self.assertEqual(self.invoke("collect")["status"], "bound")

    def test_rotated_single_reply_is_not_a_persistent_peer(self):
        self.post(self.invoke("prepare")["body"])
        self.pin()
        for suffix in ("002","003"):
            self.label = "OPS-" + suffix
            self.post(self.invoke("prepare")["body"])
            self.api.reply(self.label + "｜reply", kind="o")
            msg = self.api.records[-1]["messages"][-1]
            msg["conversation_id"] = "temporary-peer"
            self.assertEqual(self.invoke("collect")["status"], "bound")
            if suffix == "002":
                digest = self.invoke("collect", review_peer=msg["id"])["review"]
                self.assertEqual(self.invoke("collect", approve_once=digest)["total"], 1)
        origin.desktop_inbox(self.root / "private")

    @unittest.skipUnless(os.name == "nt", "Windows event")
    def test_wait_is_event_driven_and_requires_separate_transcript(self):
        import threading
        self.post(self.invoke("prepare")["body"])
        self.pin()
        self.label = "OPS-002"
        self.post(self.invoke("prepare")["body"])
        self.invoke("collect")
        self.api.reply(self.label + "｜event", kind="o")
        root = self.root / "private"
        self.assertEqual(origin.wait_return(root, "reviewer", self.label, .05)["status"], "timeout")
        signal = threading.Timer(.2, self.invoke, args=("collect",))
        signal.start()
        result = origin.wait_return(root, "reviewer", self.label, 5)
        signal.join()
        self.assertEqual(result["body"], self.label + "｜event")
        self.assertEqual(self.invoke("ack")["confirmed"], 0)
        self.output(result)
        self.assertEqual(self.invoke("ack")["confirmed"], 1)

    def test_post_waits_for_reads_and_takes_precedence(self):
        import threading
        from unittest.mock import patch, Mock
        payload = dict(action="post", key=self.label, text="test", ref=uuid.uuid4().hex)
        with patch.object(workbench, "_busy", threading.Lock()), patch.object(workbench, "_owner_post", threading.Lock()), \
             patch.object(workbench.subprocess, "run", return_value=Mock(returncode=0, stdout=b'{"status":"posted"}')) as run:
            result = []
            with workbench._busy:
                th = threading.Thread(target=lambda: result.append(workbench.invoke(self.root, payload)))
                th.start()
                for _ in range(20):
                    if workbench._owner_post.locked():
                        break
                    threading.Event().wait(.01)
                self.assertTrue(workbench._owner_post.locked())
                self.assertEqual(workbench.invoke(self.root, dict(action="check",key=self.label))["status"],"busy")
                self.assertFalse(result)
            th.join(3)
            self.assertEqual(result,[{"status":"posted"}])
            self.assertEqual(run.call_count,1)

    def test_activity_limits_and_receipts(self):
        import time, threading
        from unittest.mock import Mock
        checks = workbench.ActiveChecks(self.root, Mock(), threading.Event())
        checks.start_locked = Mock()
        item = dict(last_sent=origin.proof.stamp(), last_reply=None, bound=True, review=False, total=0,
                    owner_sent=0, outbound=1)
        before = {"example": item}
        checks.observe(before)
        self.assertTrue(checks.state("example"))
        self.assertEqual(list(origin.transfers(None, before)), [])
        later = {"example": dict(item, total=1, last_reply=origin.proof.stamp())}
        checks.observe(later)
        self.assertFalse(checks.active)
        self.assertEqual(list(origin.transfers(before, later)), [("example","in")])
        self.assertEqual(list(origin.transfers(later, later)), [])
        self.assertEqual(list(origin.transfers(later, {"example": dict(later["example"], owner_sent=1)})),
                         [("example","owner")])
        checks.observe({"expired": dict(item, last_sent="2025-01-01T00:00:00Z")})
        self.assertFalse(checks.active)
        calls = []
        def simulate(root, payload):
            calls.append(payload)
            checks.observe(later)
            return {"status": "checked"}
        checks.seen.clear()
        checks.active["example"] = [time.time() + 60, 0, 0]
        with patch.object(workbench, "invoke", simulate):
            checks.run()
        self.assertEqual(calls, [dict(action="check", key="example")])
        self.assertFalse(checks.active)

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
