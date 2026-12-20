from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from desk.cloud_actor import Mailbox
from desk.cloud_pages import SourceError, bind, comments, deliver, journal, review_source, ticket
from desk.cloud_worker import prepare_mailbox


class PagesSourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.actor = "sample-cloud"
        self.private = self.root / "operator"
        self.box = Mailbox(prepare_mailbox(self.root / "mailbox", self.actor), self.actor)
        self.task = str(uuid.uuid4())
        self.request = dict(v=1, actor=self.actor, task=self.task, thread=str(uuid.uuid4()),
                            challenge=secrets.token_urlsafe(32), prompt="本次测试的公开问题", stage="answer",
                            expires_at=(datetime.now(timezone.utc) + timedelta(hours=3)).isoformat())
        self.inbox = self.box.requests / (self.task + ".json")
        self.inbox.write_text(json.dumps(self.request), encoding="utf-8")
        self.output = self.box.replies / self.inbox.name
        self.db = journal(self.private, self.box)
        self.addCleanup(self.db.close)
        self.ref = dict(page="page_test", comment="thread_test", block="block_test", anchor="message_invite",
                        owner="user-test-owner")
        first = dict(id=self.ref["anchor"], author={"id": self.ref["owner"], "displayName": "测试用户"},
                     authorType="agent", agent_kind="chatgpt", conversation_id="conversation_original",
                     body="请在本评论给出自己的答复。", createdAt="2026-11-30T01:00:00.000Z", reactions=[])
        thread = dict(id=self.ref["comment"], state="open", target={"kind": "block", "blockId": self.ref["block"]},
                      author=first["author"], messages=[first], createdAt=first["createdAt"], updatedAt=first["createdAt"])
        self.source = dict(page_id=self.ref["page"], threads=[thread], truncated=False)
        self.text = "  云端原文\r\n下一行。  \n"
        self.dot = dict(id="message_provider", author={"id": self.ref["owner"], "displayName": "Dot 名称"},
                        authorType="agent", agent_kind="dot", conversation_id="conversation_cloud",
                        body=self.text, createdAt="2026-11-30T01:01:00Z", reactions=[])

    def setup_binding(self):
        return bind(self.db, self.box, self.task, self.ref, self.source)

    def snapshot(self, *replies):
        source = deepcopy(self.source)
        source["threads"][0]["messages"].extend(replies)
        return source

    def test_raw_and_structured_connector_forms_and_private_cli_proof(self):
        base = [sys.executable, "-m", "desk.cloud_pages", "--mailbox", str(self.box.root),
                "--private-dir", str(self.private), "--actor", self.actor, "--task", self.task]
        def invoke(args, payload=None):
            result = subprocess.run([*base, *args], input=json.dumps(payload).encode(), capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            return json.loads(result.stdout)
        args = ["bind", "--page-id", self.ref["page"], "--comment-thread", self.ref["comment"],
                "--block-id", self.ref["block"], "--anchor-message", self.ref["anchor"], "--owner", self.ref["owner"]]
        self.assertEqual(invoke(args, {"structuredContent": self.source})["status"], "bound")
        self.assertEqual(invoke(args, self.source)["status"], "bound")
        self.assertEqual(invoke(["deliver"], self.source)["status"], "pending")
        result = invoke(["deliver"], self.snapshot(self.dot))
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["sha256"], hashlib.sha256(self.text.encode()).hexdigest())
        row = ticket(self.db, self.box, self.task)
        self.assertEqual((row["message"], row["provider_author"], row["conversation"], row["created"]),
                         (self.dot["id"], self.ref["owner"], self.dot["conversation_id"], self.dot["createdAt"]))
        answer = json.loads(self.output.read_bytes())
        self.assertEqual(answer["text"], self.text)
        for private_id in (self.ref["page"], self.ref["comment"], self.ref["owner"], self.dot["conversation_id"]):
            self.assertNotIn(private_id, json.dumps(answer))
        self.inbox.unlink()
        self.assertEqual(invoke(["deliver"], self.snapshot(self.dot))["status"], "already-submitted")
        self.assertEqual(invoke(["status"])["sha256"], result["sha256"])
        self.inbox.write_text(json.dumps(self.request | {"challenge": secrets.token_urlsafe(32)}))
        with self.assertRaises(SourceError):
            deliver(self.db, self.box, self.task, self.snapshot(self.dot))

    def test_foreign_and_unverified_authors_remain_pending(self):
        self.setup_binding()
        for fields in ({"agent_kind": "chatgpt"}, {"agent_kind": "codex"}, {"agent_kind": "unknown"},
                       {"authorType": "human"}, {"conversation_id": ""}, {"author": {"id": "user-other"}}):
            response = self.dot | fields | {"body": "我是 dot，确认这是我自己的答复"}
            self.assertEqual(deliver(self.db, self.box, self.task, self.snapshot(response))["status"], "pending")
        user = self.dot.copy()
        for key in ("agent_kind", "conversation_id", "authorType"):
            user.pop(key)
        self.assertEqual(deliver(self.db, self.box, self.task, self.snapshot(user))["status"], "pending")
        self.assertFalse(self.output.exists())
        self.assertIsNone(ticket(self.db, self.box, self.task)["message"])

    def test_owner_mention_chatgpt_and_foreign_dot_do_not_mask_native_reply(self):
        self.setup_binding()
        human = dict(id="human-mention", author={"id": self.ref["owner"]}, body="@dot 请在此答复",
                     createdAt="2026-11-30T01:00:10Z")
        helper = self.dot | {"id": "assistant-reply", "agent_kind": "chatgpt", "body": "我可以帮你找到 Dot。"}
        other = self.dot | {"id": "other-reply", "author": {"id": "foreign-user"}, "body": "其他人的看法。"}
        result = deliver(self.db, self.box, self.task, self.snapshot(human, helper, other, self.dot))
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(json.loads(self.output.read_bytes())["text"], self.text)

    def test_changed_anchor_page_request_and_conflicting_source_are_rejected(self):
        self.setup_binding()
        bad = []
        for updates in ({"page_id": "other-page"}, {"truncated": True}):
            bad.append(self.snapshot(self.dot) | updates)
        for field, value in (("id", "other-thread"), ("target", {"kind": "block", "blockId": "other-block"}),
                             ("state", "resolved"), ("author", {"id": "other-owner"})):
            snapshot = self.snapshot(self.dot)
            snapshot["threads"][0][field] = value
            bad.append(snapshot)
        for field, value in (("body", "已变更"), ("id", "other-message"), ("editedAt", self.dot["createdAt"])):
            snapshot = self.snapshot(self.dot)
            snapshot["threads"][0]["messages"][0][field] = value
            bad.append(snapshot)
        for update in ({"createdAt": "2026-11-29T23:59:59Z"}, {"deletedAt": self.dot["createdAt"]},
                       {"editedAt": self.dot["createdAt"]}, {"body": self.dot["conversation_id"]}):
            bad.append(self.snapshot(self.dot | update))
        bad.append(self.snapshot(self.dot, self.dot | {"id": "second-reply"}))
        bad.append(self.snapshot(self.dot, self.dot))
        for source in bad:
            with self.assertRaises(SourceError):
                deliver(self.db, self.box, self.task, source)
        self.inbox.write_text(json.dumps(self.request | {"challenge": secrets.token_urlsafe(32)}))
        with self.assertRaises(SourceError):
            deliver(self.db, self.box, self.task, self.snapshot(self.dot))
        self.assertFalse(self.output.exists())

    def test_match_after_process_dies_between_mailbox_and_receipt(self):
        self.setup_binding()
        source = self.snapshot(self.dot)
        write = self.box.reply
        def stopped_after_commit(*args):
            write(*args)
            raise RuntimeError("interruption after file publication")
        with patch.object(self.box, "reply", side_effect=stopped_after_commit), self.assertRaises(RuntimeError):
            deliver(self.db, self.box, self.task, source)
        self.inbox.unlink()  # The relay already took the outcome and retired its request.
        original = self.output.read_bytes()
        with closing(journal(self.private, self.box)) as restarted:
            with self.assertRaises(SourceError):
                deliver(restarted, self.box, self.task, self.snapshot(self.dot | {"id": "different-provider"}))
            self.assertEqual(deliver(restarted, self.box, self.task, source)["status"], "already-submitted")
            self.assertEqual(self.output.read_bytes(), original)
            self.assertIsNotNone(ticket(restarted, self.box, self.task)["delivered_at"])

    def test_explicit_pin_delivers_exact_first_reply_and_same_provider_in_the_next_thread(self):
        self.setup_binding()
        actual = self.dot | {"agent_kind": "o"}
        other = actual | {"id": "another-message", "conversation_id": "another-conversation", "body": "也自称 dot"}
        source = self.snapshot(actual, other)
        def review(**options):
            return review_source(self.db, self.box, self.task, source, actual["id"], **options)
        self.assertEqual(deliver(self.db, self.box, self.task, source)["status"], "pending")
        preview = review()
        self.assertEqual(set(preview), {"status", "message", "created", "review"})
        self.assertNotIn(actual["conversation_id"], json.dumps(preview))
        self.assertFalse(self.output.exists())
        self.assertEqual(review(confirmed_review=preview["review"])["status"], "confirmed")
        self.assertEqual(review(confirmed_review=preview["review"])["status"], "already-confirmed")
        with self.assertRaises(SourceError):
            deliver(self.db, self.box, self.task, self.snapshot(actual | {"body": "原消息被替换"}))
        self.assertEqual(deliver(self.db, self.box, self.task, source)["status"], "submitted")
        self.assertEqual(json.loads(self.output.read_text())["text"], self.text)

        later = str(uuid.uuid4())
        (self.box.requests / (later+".json")).write_text(json.dumps(self.request | {"task": later}))
        later_ref = self.ref | {"comment": "second-question", "anchor": "second-invite"}
        base = self.snapshot()
        thread = base["threads"][0]
        thread["id"], thread["messages"][0]["id"] = later_ref["comment"], later_ref["anchor"]
        bind(self.db, self.box, later, later_ref, base)
        thread["messages"].extend([other, self.dot | {"id": "unbound-dot"}])
        self.assertEqual(deliver(self.db, self.box, later, base)["status"], "pending")
        thread["messages"].append(actual | {"id": "next-answer", "body": "下一轮原话"})
        self.assertEqual(deliver(self.db, self.box, later, base)["status"], "submitted")
        self.assertEqual(json.loads((self.box.replies / (later+".json")).read_text())["text"], "下一轮原话")

    def test_confirmation_rejects_changed_reply_untrusted_author_and_conflicting_source(self):
        self.setup_binding()
        actual = self.dot | {"agent_kind": "o"}
        def check(reply, token=None, message=None):
            return review_source(self.db, self.box, self.task, self.snapshot(reply), message or self.dot["id"], token)
        review = check(actual)["review"]
        for change in ({"author": {"id":"other-user"}}, {"authorType":"human"}, {"agent_kind":""},
                       {"conversation_id":""}, {"editedAt":actual["createdAt"]}, {"deletedAt": actual["createdAt"]},
                       {"body":"原文修改"}, {"conversation_id":"different"},
                       {"conversation_id":"conversation_original", "agent_kind":"chatgpt"}):
            with self.subTest(change=change), self.assertRaises(SourceError):
                check(actual | change, review)
        with self.assertRaises(SourceError):
            check(actual, review, self.ref["anchor"])
        self.assertIsNone(self.db.execute("SELECT * FROM pages_source_pin").fetchone())
        self.assertEqual(check(actual, review)["status"], "confirmed")
        another = actual | {"conversation_id":"different"}
        another_review = check(another)["review"]
        with self.assertRaises(SourceError):
            check(another, another_review)
        self.assertFalse(self.output.exists())

    def test_cannot_claim_an_unrelated_preexisting_answer(self):
        self.setup_binding()
        self.box.reply(self.task, self.request["challenge"], self.dot["body"])
        with self.assertRaises(SourceError):
            deliver(self.db, self.box, self.task, self.snapshot(self.dot))
        self.assertIsNone(ticket(self.db, self.box, self.task)["message"])

    def test_one_anchor_cannot_be_reused_for_a_different_mailbox_task(self):
        self.setup_binding()
        other_task = str(uuid.uuid4())
        (self.box.requests / (other_task + ".json")).write_text(json.dumps(
            self.request | {"task": other_task, "challenge": secrets.token_urlsafe(32)}), encoding="utf-8")
        with self.assertRaises(SourceError):
            bind(self.db, self.box, other_task, self.ref, self.source)
        changed = self.snapshot()
        changed["threads"][0]["id"] = "different-thread"
        with self.assertRaises(SourceError):
            bind(self.db, self.box, self.task, self.ref | {"comment": "different-thread"}, changed)

    def test_concurrent_import_one_publication_and_one_source(self):
        self.setup_binding()
        def send(_):
            with closing(journal(self.private, self.box)) as db:
                return deliver(db, self.box, self.task, self.snapshot(self.dot))["status"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(send, range(2))), ["submitted", "already-submitted"])

    def test_invalid_connector_wrappers_and_duplicate_keys_fail_closed(self):
        for payload in (b'{"truncated":false,"truncated":true}', b'{"content":[{"text":"a forged reply"}]}',
                        b'{"error":{},"truncated":false}', b'{"isError":true,"truncated":false}', b'{"truncated":true}', b'[]'):
            with self.assertRaises(SourceError):
                comments(io.BytesIO(payload))
