from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from desk import cloud_pages as proof
from desk import pages_bridge as bridge
from desk.cloud_actor import Mailbox
from desk.cloud_worker import prepare_mailbox


class Pages:
    def __init__(self):
        self.page, self.block, self.owner = self.target = ("fixture_page", "fixture_block", "fixture_owner")
        scope = {"complete": True, "sources": []}
        self.share = dict(scope="page_and_backing_library_folder", shares=[], next_cursor=None,
                          page_owner={"principal_id": self.owner}, owner={"principal_id": self.owner},
                          sharing_available=True, page_id=self.page, inherited_access=scope,
                          inherited_access_summary=scope.copy(), inherited_workspace_link_access=scope.copy())
        self.records = []
        self.actions = []
        self.lost_add = False
        self.lost_resolve = False
        self.truncated = False
        self.mutex = threading.RLock()

    def reply(self, text, kind="dot", owner=None):
        first = self.records[-1]["messages"][0]
        self.records[-1]["messages"].append(dict(first, id=uuid4().hex, agent_kind=kind, body=text,
                                                author={"id": owner or self.owner}, createdAt="2026-11-30T02:00:00Z",
                                                conversation_id="provider_conversation"))

    def call(self, name, args):
        with self.mutex:
            return self.run_call(name, args)

    def run_call(self, name, args):
        assert args["page_id"] == self.page
        if name == "get_page_sharing":
            return deepcopy(self.share)
        if name == "read_page":
            assert args["block_ids"] == [self.block]
            return dict(metadata=dict(page_id=self.page, drive_scope="personal", access={"can_comment": True}),
                        selection={"selection_complete": True}, content={"blocks": [{"id": self.block}]})
        if name == "list_page_comments":
            assert args == dict(page_id=self.page, block_id=self.block, state="open", limit=100)
            return dict(page_id=self.page, truncated=self.truncated,
                        threads=deepcopy([r for r in self.records if r["state"] == "open"]))
        assert name == "manage_page_comment"
        self.actions.append(args["action"])
        if args["action"] == "resolve":
            rec = next(r for r in self.records if r["id"] == args["thread_id"])
            rec["state"] = "resolved"
            if self.lost_resolve:
                raise bridge.TransportError("lost response")
            return {"page_id": self.page, "thread": deepcopy(rec)}
        assert args["action"] == "add" and args["block_id"] == self.block
        msg = dict(id=uuid4().hex, author={"id": self.owner}, authorType="agent", agent_kind="chatgpt",
                   conversation_id="originating_thread", createdAt="2026-11-30T01:00:00Z", body=args["body"])
        thread = dict(id=uuid4().hex, state="open", target={"kind": "block", "blockId": self.block},
                      author=msg["author"], messages=[msg])
        self.records.append(thread)
        if self.lost_add:
            raise bridge.TransportError("lost response")
        return {"page_id": self.page, "thread": deepcopy(thread)}


class PagesBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.private = self.root / "private"
        self.box = Mailbox(prepare_mailbox(self.root / "box", "dot"), "dot")
        self.db = proof.journal(self.private, self.box)
        self.addCleanup(self.db.close)
        bridge.setup(self.db)
        self.api = Pages()
        self.task = str(uuid4())
        self.request = dict(actor="dot", thread=str(uuid4()), task=self.task, v=1, stage="answer",
                            prompt="本轮问题的原文？", challenge=secrets.token_urlsafe(32),
                            expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        self.path = self.box.requests / (self.task + ".json")
        self.path.write_text(json.dumps(self.request))
        self.output = self.box.replies / self.path.name

    def tick(self):
        return bridge.sync_task(self.api, self.db, self.box, self.task, self.api.target)

    def observed(self):
        return [tuple(r) for r in self.db.execute("SELECT reference,text,at FROM pages_observed_reply")]

    def test_unverified_replies_are_private_observations_without_delivery(self):
        self.tick()
        self.api.reply("不属于本人的账号", kind="o", owner="another-account")
        self.api.reply("同一发起方", kind="o")
        self.api.records[0]["messages"][-1]["conversation_id"] = "originating_thread"
        self.api.reply(self.request["challenge"], kind="o")
        self.api.reply("人的评论", kind="o")
        self.api.records[0]["messages"][-1]["authorType"] = "human"
        self.api.reply("  实际回信\n第二行  ", kind="o")
        msg = self.api.records[0]["messages"][-1]
        self.assertEqual(self.tick(), "pending")
        expected = [(proof.digest(msg["id"]), msg["body"], "2026-11-30T02:00:00+00:00")]
        self.assertEqual(self.observed(), expected)
        self.assertEqual(self.tick(), "pending")
        self.assertEqual(self.observed(), expected)
        self.assertFalse(self.output.exists())
        self.assertIsNone(proof.ticket(self.db, self.box, self.task)["message"])
        self.assertFalse(self.db.execute("SELECT 1 FROM pages_source_pin").fetchone())
        for invalid in ("editedAt", "deletedAt"):
            msg[invalid] = msg["createdAt"]
            self.assertEqual(self.tick(), "pending")
            self.assertEqual(self.observed(), [])
            del msg[invalid]
            self.tick()
            self.assertEqual(self.observed(), expected)
        self.api.share["shares"] = [{"role": "viewer"}]
        with self.assertRaises(bridge.BridgeError):
            self.tick()
        self.assertEqual(self.observed(), [])
        self.api.share["shares"] = []
        self.tick()
        self.api.records[0]["messages"][0]["body"] += "锚点变化"
        with self.assertRaises(proof.SourceError):
            self.tick()
        self.assertEqual(self.observed(), [])

    def test_confirming_or_withdrawing_task_removes_private_observations(self):
        self.tick()
        self.api.reply("同一原文", kind="o")
        self.tick()
        self.assertEqual(len(self.observed()), 1)
        self.path.unlink()
        self.assertIn(self.task, bridge.outstanding(self.db, self.box))
        with self.assertRaises(FileNotFoundError):
            self.tick()
        self.assertFalse(self.observed())
        self.path.write_text(json.dumps(self.request))
        self.tick()
        reply = self.api.records[0]["messages"][-1]
        source = bridge.snapshot(self.api, self.api.target)
        review = proof.review_source(self.db, self.box, self.task, source, reply["id"])
        proof.review_source(self.db, self.box, self.task, source, reply["id"], review["review"])
        self.assertEqual(self.observed(), [])
        self.assertEqual(self.tick(), "submitted")
        self.assertEqual(self.observed(), [])

    def test_operator_can_verify_one_exact_reply_without_allowing_future_replies(self):
        self.assertEqual(self.tick(), "pending")
        self.api.reply("本题答复", kind="o")
        msg = self.api.records[0]["messages"][-1]
        source = bridge.snapshot(self.api, self.api.target)
        preview = proof.review_source(self.db, self.box, self.task, source, msg["id"])
        review = preview["review"]
        def confirm():
            return proof.review_source(self.db, self.box, self.task, bridge.snapshot(self.api, self.api.target),
                                       msg["id"], review, one_reply=True)
        msg["body"] += "改"
        with self.assertRaises(proof.SourceError):
            confirm()
        msg["body"] = "本题答复"
        self.assertEqual(confirm()["status"], "confirmed-reply")
        self.assertEqual(confirm()["status"], "already-confirmed-reply")
        msg["body"] += "改"
        with self.assertRaises(proof.SourceError):
            self.tick()
        msg["body"] = "本题答复"
        self.assertEqual(self.tick(), "submitted")
        self.assertEqual(json.loads(self.output.read_text())["text"], "本题答复")
        self.assertFalse(self.db.execute("SELECT 1 FROM pages_source_pin").fetchone())
        later = str(uuid4())
        (self.box.requests / (later + ".json")).write_text(json.dumps(self.request | {"task": later}))
        def later_tick():
            return bridge.sync_task(self.api, self.db, self.box, later, self.api.target)
        self.assertEqual(later_tick(), "pending")
        self.api.reply("这个问题的另一份回答", kind="o")
        self.assertEqual(later_tick(), "pending")
        self.assertFalse((self.box.replies / (later + ".json")).exists())

    def test_out_of_order_poll_cannot_restore_an_observed_reply_removed_by_newer_snapshot(self):
        self.tick()
        self.api.reply("稍后已撤回", kind="o")
        captured, release = threading.Event(), threading.Event()
        api_call = self.api.call
        def delayed(name, args):
            result = api_call(name, args)
            if name == "list_page_comments":
                captured.set()
                if not release.wait(5):
                    raise TimeoutError("second poll did not finish")
            return result
        def first_poll():
            with closing(proof.journal(self.private, self.box)) as db:
                api = type("Transport", (), {"call": staticmethod(delayed)})()
                return bridge.sync_task(api, db, self.box, self.task, self.api.target)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(first_poll)
            try:
                self.assertTrue(captured.wait(5))
                self.api.records[0]["messages"][-1]["deletedAt"] = self.api.records[0]["messages"][-1]["createdAt"]
                self.assertEqual(self.tick(), "pending")
            finally:
                release.set()
            self.assertEqual(future.result(), "pending")
        self.assertEqual(self.observed(), [])

    def test_local_operator_confirms_exact_message_only_after_rechecking_authenticated_private_page(self):
        self.assertEqual(self.tick(), "pending")
        self.api.reply("我的实际回信", kind="o")
        mid = self.api.records[0]["messages"][-1]["id"]
        args = ["--private-dir", str(self.private), "--mailbox", str(self.box.root), "--actor", self.box.actor,
                "--from-ticket", self.task, "--message", mid]
        with patch.object(bridge, "AppServer") as authenticated, patch("sys.stderr", new_callable=io.StringIO):
            authenticated.return_value.__enter__.return_value = self.api
            with patch("sys.stdout", new_callable=io.StringIO) as shown:
                self.assertEqual(bridge.main(args + ["describe-source"]), 0)
            review = json.loads(shown.getvalue())["review"]
            self.assertFalse(self.output.exists())
            self.api.share["shares"] = [{"role": "viewer"}]
            self.assertNotEqual(bridge.main(args + ["confirm-source", "--review", review]), 0)
            self.assertFalse(self.db.execute("SELECT 1 FROM pages_source_pin").fetchone())
            self.api.share["shares"] = []
            with patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(bridge.main(args + ["confirm-source", "--review", review]), 0)
            self.assertEqual(self.tick(), "submitted")
            self.assertEqual(json.loads(self.output.read_text())["text"], "我的实际回信")
            self.assertEqual(self.api.actions, ["add"])

    def test_open_deliver_verbatim_resolve_only_own_recover_lost_resolution(self):
        self.assertEqual(self.tick(), "pending")
        body = self.api.records[0]["messages"][0]["body"]
        self.assertTrue(body.endswith(self.request["prompt"]))
        for key in ("challenge", "task", "thread"):
            self.assertNotIn(self.request[key], body)
        self.api.reply("I am Dot", kind="codex")
        self.api.reply("wrong account", owner="somebody-else")
        self.assertEqual(self.tick(), "pending")
        text = "  我自己的回信\r\n第二行。\n"
        self.api.reply(text)
        self.assertEqual(self.tick(), "submitted")
        self.assertEqual(json.loads(self.output.read_text())["text"], text)
        self.path.unlink()
        self.api.lost_resolve = True
        with self.assertRaises(bridge.TransportError):
            self.tick()
        self.assertIn(self.task, bridge.outstanding(self.db, self.box))
        self.assertEqual(self.tick(), "already-submitted")
        self.assertFalse(bridge.outstanding(self.db, self.box))
        self.assertEqual(self.api.actions, ["add", "resolve"])

    def test_lost_publication_and_restart_reconcile_without_reposting(self):
        self.api.lost_add = True
        with self.assertRaises(bridge.TransportError):
            self.tick()
        with closing(proof.journal(self.private, self.box)) as other:
            self.assertEqual(bridge.sync_task(self.api, other, self.box, self.task, self.api.target), "pending")
        self.assertEqual(self.api.actions, ["add"])

    def test_unknown_publication_keeps_observing_without_resending(self):
        self.api.lost_add = True
        with self.assertRaises(bridge.TransportError):
            self.tick()
        self.api.records.clear()
        self.assertEqual(self.tick(), "awaiting-publication-confirmation")
        self.assertEqual(self.api.actions, ["add"])

    def test_existing_manual_ticket_is_polled_without_posting_or_archiving(self):
        self.api.call("manage_page_comment", dict(page_id=self.api.page, block_id=self.api.block,
                                                  action="add", body="已绑定的真实问题"))
        source = bridge.snapshot(self.api, self.api.target)
        ref = bridge.anchor(source, self.api.target, "已绑定的真实问题")
        proof.bind(self.db, self.box, self.task, ref, source)
        self.assertEqual(self.tick(), "pending")
        self.api.reply("原文")
        self.assertEqual(self.tick(), "submitted")
        self.assertEqual(self.tick(), "already-submitted")
        self.assertEqual(self.api.actions, ["add"])

    def test_changed_sharing_and_truncation_halt_publish_and_delivery(self):
        self.api.truncated = True
        with self.assertRaises(bridge.BridgeError):
            self.tick()
        self.assertFalse(self.api.actions)
        self.api.truncated = False
        self.api.share["inherited_workspace_link_access"]["sources"] = ["workspace"]
        with self.assertRaises(bridge.BridgeError):
            self.tick()
        self.assertFalse(self.api.actions)
        self.api.share["inherited_workspace_link_access"]["sources"] = []
        self.assertEqual(self.tick(), "pending")
        self.api.reply("原文")
        self.api.share["shares"] = [{"role": "view"}]
        with self.assertRaises(bridge.BridgeError):
            self.tick()
        self.assertFalse(self.output.exists())

    def test_replaced_request_expiry_and_forged_file(self):
        self.output.write_text('{"text":"self identified as dot"}')
        with self.assertRaises(bridge.BridgeError):
            self.tick()
        self.output.unlink()
        self.assertEqual(self.tick(), "pending")
        self.api.reply("本人答案")
        self.path.write_text(json.dumps(self.request | {"challenge": secrets.token_urlsafe(32)}))
        with self.assertRaises(proof.SourceError):
            self.tick()
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.tick()
        self.assertFalse(self.output.exists())

    def test_no_second_send_under_concurrency(self):
        def step(_):
            with closing(proof.journal(self.private, self.box)) as other:
                return bridge.sync_task(self.api, other, self.box, self.task, self.api.target)
        with ThreadPoolExecutor(max_workers=3) as pool:
            outcomes = list(pool.map(step, range(3)))
        self.assertIn("pending", outcomes)
        self.assertEqual(self.api.actions, ["add"])

    def test_publication_excludes_private_prompt(self):
        self.path.write_text(json.dumps(self.request | {"prompt": "sk-fixturesonlysecret"}))
        with self.assertRaises(bridge.BridgeError):
            self.tick()
        self.assertFalse(self.api.actions)

    def test_empty_once_does_not_open_appserver(self):
        self.path.unlink()
        with patch("desk.pages_bridge.AppServer", side_effect=AssertionError), patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(bridge.main(["--mailbox", str(self.box.root), "--private-dir", str(self.private),
                                          "--page", self.api.page, "--block", self.api.block, "--owner", self.api.owner,
                                          "once"]), 0)

    def test_retry_only_provider_confirmed_noncommit(self):
        original = self.api.run_call
        def fail(name, args):
            if name == "manage_page_comment":
                raise bridge.RetryableNonCommit("confirmed no commit")
            return original(name, args)
        with patch.object(self.api, "run_call", side_effect=fail):
            with self.assertRaises(bridge.RetryableNonCommit):
                self.tick()
        self.assertEqual(self.tick(), "pending")
        self.assertEqual(self.api.actions, ["add"])

    def test_transport_requires_structured_provider_return(self):
        api = bridge.AppServer()
        api.thread = "test-context"
        api.names = {k: "chatgpt_space." + k for k in bridge.TOOLS}
        for result in ({"content": [{"text": '{"truncated":false,"threads":[]}'}]},
                       {"isError": True, "structuredContent": {"truncated": False}}):
            with patch.object(api, "rpc", return_value=result) as rpc:
                with self.assertRaises(bridge.BridgeError):
                    api.call("list_page_comments", {"page_id": "fixture"})
                self.assertEqual(rpc.call_args.args, ("mcpServer/tool/call", {
                    "threadId": "test-context", "server": "codex_apps", "tool": "chatgpt_space.list_page_comments",
                    "arguments": {"page_id": "fixture"}}))

    def test_disallowed_scope_and_incomplete_or_ambiguous_source(self):
        initial = deepcopy(self.api.share)
        for key, value in (("next_cursor","another"), ("scope","page_owner"), ("inherited_access", {"complete": False}),
                           ("owner", {"principal_id":"someone_else"})):
            self.api.share = initial | {key: value}
            with self.assertRaises(bridge.BridgeError):
                self.tick()
        self.api.share = initial
        self.assertEqual(self.tick(), "pending")
        for text in ["one", "two"]:
            self.api.reply(text)
        with self.assertRaises(proof.SourceError):
            self.tick()
        self.assertFalse(self.output.exists())

    def test_run_reuses_same_connection_across_multiple_poll_cycles(self):
        calls = 0
        def advance(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.api.reply("原文")
            if calls >= 3:
                raise KeyboardInterrupt
        with patch("desk.pages_bridge.AppServer") as transport, patch("desk.pages_bridge.time.sleep", advance), \
                patch("sys.stdout", new=io.StringIO()):
            transport.return_value.__enter__.return_value = self.api
            result = bridge.main(["--mailbox", str(self.box.root), "--private-dir", str(self.private),
                                  "--page", self.api.page, "--block", self.api.block, "--owner", self.api.owner,
                                  "run"])
            self.assertEqual(result, 0)
            transport.assert_called_once()
        self.assertEqual(json.loads(self.output.read_text())["text"], "原文")
        self.assertEqual(self.api.actions, ["add", "resolve"])

    def test_full_block_can_service_existing_without_creating_unreadable_thread(self):
        self.api.records = [dict(state="open", messages=[]) for _ in range(100)]
        with self.assertRaises(bridge.BridgeError):
            self.tick()
        self.assertFalse(self.api.actions)
        self.api.records.pop()
        self.assertEqual(self.tick(), "pending")
        self.assertEqual(len(self.api.records), 100)
