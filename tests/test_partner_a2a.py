"""Synthetic partner contract tests with the real paired gateway, registry, and thread store."""
import json
from pathlib import Path
import secrets
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from desk import peer_dialog, persona
from desk.admin import init
from desk.enrollment import identities
from desk.pair import PairRelay
from desk.pair_registry import Registry
from desk.partner_a2a import exchange, ProtocolError, Provider
from desk.store import Fault, Store
from desk.worker import RemoteError


class ProviderFixture(Provider):
    def __init__(self):
        super().__init__("https://synthetic.example/card", "https://synthetic.example/tasks", "public-question")
        self.submissions = []
        self.queries = []
        self.state = "completed"
        self.rewrite_history = False
        self.answer = "  合成答复，保留换行。\n"
        self.after_get = lambda: None

    def fetch(self, url, body=None):
        if url == self.card and body is None:
            return {"protocolVersion": "0.3.0", "url": self.rpc, "skills": [{"id": self.skill}]}
        if body["method"] == "message/send":
            self.submissions.append(body["params"]["message"])
            result = {"id": "remote-receipt-7", "kind": "task", "status": {"state": "submitted"}}
        else:
            if body["method"] != "tasks/get":
                raise AssertionError("unexpected method")
            self.queries.append(body["params"])
            self.after_get()
            original = self.submissions[-1]
            history = [original | {"messageId": "someone-else"}] if self.rewrite_history else [original]
            result = {"id": "remote-receipt-7", "kind": "task", "history": history,
                      "status": {"state": self.state, "timestamp": "2026-11-30T00:00:00Z"},
                      "artifacts": [{"parts": [{"kind": "text", "text": self.answer}]}]}
        return {"jsonrpc": "2.0", "id": body["id"], "result": result}


class PartnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.home = root / "device"
        self.home.mkdir(mode=0o700)
        init(root, seed_demo=True)
        identity = identities(root)
        self.store = Store(root / "central.sqlite", identity)
        peer_dialog.prepare(self.store)
        self.thread = self.store.handle("owner", "POST", "/api/threads", {
            "key": "thread", "title": "仅供中继的标题", "scope": "demo"})["id"]
        self.store.handle("owner", "POST", "/api/threads/" + self.thread + "/messages", {
            "key": "internal", "text": "留在中继的上下文"})
        (root / "pairing").mkdir()
        self.registry = Registry(root / "pairing")
        pair = SimpleNamespace(store=self.store, registry=self.registry, identities=identity,
                               state=root, server_address=("relay", 0), worker_only=False)
        invitation = persona.handle(pair, "owner", "POST", "/api/personas/invite", {
            "id": "partner", "thread_id": self.thread, "key": "single-question", "question": "给一条公开测试答复"})
        self.task = invitation["task_id"]
        secret = secrets.token_urlsafe(32)
        self.grant = self.registry.exchange({"device": secrets.token_urlsafe(32), "access": secret,
                                             "expected_actor": "partner", "code": invitation["code"]}, True)

        def call(route, body=None):
            try:
                return PairRelay.paired_request(pair, "GET" if body is None else "POST",
                                                route, body or {}, "Bearer " + secret, "peer")
            except Fault as exc:
                raise RemoteError(str(exc), exc.status) from exc
        self.client = SimpleNamespace(call=call)
        self.provider = ProviderFixture()

    def step(self, recover=None):
        return exchange(self.client, self.grant, self.home, self.provider, self.task, recover)

    def receipts(self):
        thread = self.store.handle("owner", "GET", "/api/threads/" + self.thread)
        return [m for m in thread["messages"] if m["kind"] == "succeeded"]

    def test_distinct_get_and_original_receipt_required_idempotent_resume(self):
        self.provider.state = "working"
        self.assertEqual(self.step()["status"], "awaiting-provider")
        self.assertFalse(self.receipts())
        self.provider.state = "completed"
        result = self.step()
        self.assertEqual(result["status"], "reconciled")
        self.assertEqual(result["remote"], "remote-receipt-7")
        message, = self.receipts()
        self.assertEqual(result["receipt"], message["id"])
        self.assertEqual(message["text"], self.provider.answer)
        self.assertEqual(self.step(), result)
        self.assertEqual(len(self.provider.submissions), 1)
        device_view = json.dumps(self.client.call("/api/threads/" + self.thread), ensure_ascii=False)
        self.assertNotIn("仅供中继的标题", device_view)
        self.assertNotIn("留在中继的上下文", device_view)
        sent = json.dumps(self.provider.submissions, ensure_ascii=False)
        self.assertNotIn(self.task, sent)
        self.assertNotIn(self.thread, sent)
        self.assertNotIn("留在中继的上下文", sent)
        self.assertNotIn(self.provider.submissions[0]["messageId"], json.dumps(message))

    def test_changed_history_never_completes(self):
        self.provider.rewrite_history = True
        with self.assertRaisesRegex(ProtocolError, "随机消息号"):
            self.step()
        self.assertFalse(self.receipts())

    def test_audit_rereads_provider_and_detects_changed_answer(self):
        self.step()
        result = exchange(self.client, self.grant, self.home, self.provider, self.task, audit=True)
        self.assertIn("provider_rechecked_at", result)
        self.provider.answer = "已被厂商改写的合成答复"
        with self.assertRaisesRegex(ProtocolError, "回复不一致"):
            exchange(self.client, self.grant, self.home, self.provider, self.task, audit=True)
        self.assertEqual(len(self.provider.submissions), 1)
        self.assertEqual(len(self.receipts()), 1)

    def test_revoke_during_remote_call_rejects_late_reply(self):
        self.provider.after_get = lambda: self.registry.revoke("partner")
        with self.assertRaises(RemoteError) as exc:
            self.step()
        self.assertEqual(exc.exception.status, 401)
        self.assertFalse(self.receipts())

    def test_lost_send_response_does_not_redispatch_and_supports_corroborated_recovery(self):
        original = self.provider.call
        def lose_response(method, params):
            result = original(method, params)
            if method == "message/send":
                raise RemoteError("lost response")
            return result
        with patch.object(self.provider, "call", side_effect=lose_response):
            self.assertEqual(self.step()["status"], "outcome-unknown")
        self.assertEqual(self.step()["status"], "outcome-unknown")
        self.assertFalse(self.receipts())
        with self.assertRaises(ProtocolError):
            self.step("wrong-task")
        self.assertEqual(self.step("remote-receipt-7")["status"], "reconciled")
        self.assertEqual(len(self.provider.submissions), 1)

    def test_final_event_lost_before_or_after_commit_recovers_while_provider_offline(self):
        original = self.client.call
        mode = "before"
        def lose_receipt(route, body=None):
            if body and body.get("status") == "succeeded":
                if mode == "after":
                    original(route, body)
                raise RemoteError("中继响应丢失")
            return original(route, body)

        with patch.object(self.client, "call", side_effect=lose_receipt):
            with self.assertRaises(RemoteError):
                self.step()
            self.assertFalse(self.receipts())
            mode = "after"
            with patch.object(self.provider, "discover", side_effect=AssertionError("无需再联系厂商")):
                with self.assertRaises(RemoteError):
                    self.step()
        self.assertEqual(self.step()["status"], "reconciled")
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual(len(self.provider.submissions), 1)

    def test_expired_provider_record_cannot_complete(self):
        self.provider.state = "working"
        self.step()
        with patch.object(self.provider, "call", side_effect=RemoteError("厂商记录已删除", 410)):
            with self.assertRaises(RemoteError):
                self.step()
        thread = self.store.handle("owner", "GET", "/api/threads/" + self.thread)
        self.assertEqual(thread["tasks"][0]["status"], "failed")
        self.assertFalse(self.receipts())

    def test_changed_skill_endpoint_or_wrong_task_block_before_send(self):
        with self.assertRaises(ValueError):
            Provider("https://synthetic.example/card", "https://other.example/tasks", "example")
        with self.assertRaises(ValueError):
            exchange(self.client, self.grant, self.home, self.provider, str(uuid.uuid4()))
        with patch.object(self.provider, "fetch", return_value={"protocolVersion": "0.3.0", "url": self.provider.rpc,
                                                               "skills": [{"id": "different"}]}):
            with self.assertRaises(ProtocolError):
                self.step()
        self.assertFalse(self.provider.submissions)
