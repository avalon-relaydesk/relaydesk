from contextlib import closing
import json
from pathlib import Path
import secrets
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from desk.cloud_worker import (MEMBER_FILE, load_message, mailbox_step, prepare_mailbox, publish_once,
                               validate_reply, validate_request, withdraw_mailbox)
from desk.store import Fault, Store
from desk.worker import RemoteError


class Client:
    url = "https://private-test.invalid"

    def __init__(self, store, actor):
        self.store, self.actor = store, actor
        self.drop_ack = False

    def call(self, path, data=None):
        try:
            result = self.store.handle(self.actor, "GET" if data is None else "POST", path, data)
        except Fault as exc:
            raise RemoteError("测试中继请求被拒", exc.status) from None
        if self.drop_ack and data and data.get("status") == "succeeded":
            self.drop_ack = False
            raise RemoteError("模拟终态响应丢失")
        return result


class CloudWorkerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        ids = {a: dict(role="user" if a == "owner" else "agent", scopes=["demo"])
               for a in ("owner", "dot", "peer")}
        self.store = Store(self.root / "store.sqlite", ids, lease_seconds=10.0)
        self.owner = Client(self.store, "owner")
        self.clients = {a: Client(self.store, a) for a in ("dot", "peer")}
        self.tid = self.owner.call("/api/threads", {"key": "create", "scope": "demo", "title": "邮箱问答"})["id"]
        self.path = "/api/threads/" + self.tid

    def dispatch(self, **extra):
        data = dict(key="dispatch", goal="可用的颜色是什么", hint="synthetic", acceptance="给出依据",
                    version="v1", target="dot", action="inspect", mode="question")
        return self.owner.call(self.path + "/tasks", data | extra)["id"]

    def tasks(self):
        return self.owner.call(self.path)["tasks"]

    def step(self, tid):
        task = next(t for t in self.tasks() if t["id"] == tid)
        actor = task["target"]
        grant = dict(actor=actor, task=tid, thread=self.tid, device_until=time.time()+86400)
        mailbox_step(self.clients[actor], grant, task, self.root / (actor + "-private"), self.root / actor)
        return next(t for t in self.tasks() if t["id"] == tid)["status"]

    def req(self, tid, actor="dot"):
        return self.root / actor / "requests" / (tid + ".json")

    def respond(self, tid, text, actor="dot", **overrides):
        request = load_message(self.req(tid, actor))
        reply = {k: request[k] for k in ("v", "actor", "thread", "task", "challenge")}
        reply.update(text=text, **overrides)
        return publish_once(self.root / actor / "replies" / (tid + ".json"), reply)

    def test_exact_cloud_original_one_challenge_survives_restart_and_lost_ack(self):
        tid = self.dispatch()
        self.assertEqual(self.step(tid), "running")
        req = load_message(self.req(tid))
        self.assertEqual(req["stage"], "direct")
        self.assertEqual(set(req), {"v", "actor", "thread", "task", "challenge", "expires_at", "stage", "prompt"})
        self.assertEqual(self.step(tid), "running")
        self.assertEqual(req, load_message(self.req(tid)))
        response = "云端自己的观察。\n第二行保留。"
        self.assertTrue(self.respond(tid, response))
        self.clients["dot"].drop_ack = True
        with self.assertRaises(RemoteError):
            self.step(tid)
        self.assertEqual(self.step(tid), "succeeded")
        self.assertFalse(self.req(tid).exists())
        finals = [m for m in self.owner.call(self.path)["messages"] if m["kind"] == "succeeded"]
        self.assertEqual([(m["actor"], m["text"]) for m in finals], [("dot", response)])
        self.assertEqual(finals[0]["details"]["conclusion"], response)
        self.assertNotIn(req["challenge"], json.dumps(self.owner.call(self.path)))

    def test_lease_expires_while_remote_is_away_and_resume_keeps_same_request(self):
        tid = self.dispatch()
        self.step(tid)
        original = load_message(self.req(tid))
        with closing(sqlite3.connect(self.root / "store.sqlite")) as server, server:
            server.execute("UPDATE tasks SET lease_end=0 WHERE id=?", (tid,))
        self.assertEqual(self.step(tid), "running")
        self.assertEqual(original, load_message(self.req(tid)))
        self.respond(tid, "断线后的原始回应。")
        self.assertEqual(self.step(tid), "succeeded")
        thread = self.owner.call(self.path)
        self.assertEqual(sum(m["kind"] == "succeeded" for m in thread["messages"]), 1)
        self.assertEqual(sum(m["kind"] == "accepted" for m in thread["messages"]), 2)

    def test_agent_and_challenge_must_match_and_symlink_is_refused(self):
        tid = self.dispatch()
        self.step(tid)
        request = load_message(self.req(tid))
        for field, wrong in (("actor", "peer"), ("task", self.tid), ("thread", tid),
                             ("challenge", secrets.token_urlsafe(32))):
            reply = {k: request[k] for k in ("v", "actor", "thread", "task", "challenge")}
            reply.update(text="一段内容")
            reply[field] = wrong
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_reply(reply, request)
        self.respond(tid, "不属于该挑战的发言", challenge=secrets.token_urlsafe(32))
        self.assertEqual(self.step(tid), "failed")
        self.assertNotIn("不属于该挑战的发言", json.dumps(self.owner.call(self.path), ensure_ascii=False))
        link = self.root / "symlink.json"
        try:
            link.symlink_to(self.root / "dot" / MEMBER_FILE)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
        else:
            with self.assertRaises(ValueError):
                load_message(link)
        with self.assertRaises(ValueError):
            prepare_mailbox(self.root / "dot", "peer")

    def test_expired_or_revoked_request_cannot_publish_reply(self):
        tid = self.dispatch()
        with patch("desk.cloud_worker.LIFETIME", .1):
            self.step(tid)
        request = load_message(self.req(tid))
        self.respond(tid, "迟到的原文")
        time.sleep(.15)
        with self.assertRaises(ValueError):
            validate_request(request, "dot")
        self.assertEqual(self.step(tid), "failed")
        self.assertFalse(self.req(tid).exists())
        again = self.dispatch(key="more")
        self.step(again)
        old = load_message(self.req(again))
        self.respond(again, "已撤销的答复")
        withdraw_mailbox(self.root / "any-other-home", self.root / "dot")
        self.assertTrue(self.req(again).exists())
        withdraw_mailbox(self.root / "dot-private", self.root / "dot")
        self.assertFalse(self.req(again).exists())
        publish_once(self.req(again), old)  # delayed synchronization cannot resurrect authority
        self.assertEqual(self.step(again), "failed")
        self.assertFalse(self.req(again).exists())
        self.assertNotIn("已撤销的答复", json.dumps(self.owner.call(self.path), ensure_ascii=False))

    def test_ask_answer_summary_are_separate_cloud_statements(self):
        root_id = self.dispatch(peer="peer")
        statements = ("请对方核对显示颜色。", "我看到的是紫色。", "对方确认是紫色，这来自对方的现场观察。")
        for stage, actor, text in zip(("ask", "answer", "summary"), ("dot", "peer", "dot"), statements):
            part = next(t for t in self.tasks() if t["discussion"]["stage"] == stage)
            self.step(part["id"])
            req = load_message(self.req(part["id"], actor))
            if stage == "answer":
                self.assertIn(statements[0], req["prompt"])
            elif stage == "summary":
                self.assertIn(statements[1], req["prompt"])
            self.respond(part["id"], text, actor)
            self.assertEqual(self.step(part["id"]), "succeeded")
        all_events = self.owner.call(self.path)["messages"]
        self.assertEqual([(m["actor"], m["text"]) for m in all_events if m["kind"] == "succeeded"],
                         list(zip(("dot", "peer", "dot"), statements)))
        self.assertEqual(next(t for t in self.tasks() if t["id"] == root_id)["status"], "succeeded")

    def test_bootstrap_is_closed_without_fabricating_cloud_work(self):
        tid = self.dispatch(mode="", goal="读取测试项目版本", key="pair-bootstrap")
        self.assertEqual(self.step(tid), "failed")
        self.assertFalse(self.req(tid).exists())
        final = self.owner.call(self.path)["messages"][-1]
        self.assertIn("云端未执行", final["text"])
        self.assertFalse(any(m["kind"] == "succeeded" for m in self.owner.call(self.path)["messages"]))


if __name__ == "__main__":
    unittest.main()
