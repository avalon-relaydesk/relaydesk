from contextlib import ExitStack, closing
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from desk import owner_chat
from desk.admin import init
from desk.server import Relay
from desk.worker import Client, RemoteError


class OwnerChatTests(unittest.TestCase):
    def setUp(self):
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.state = init(Path(cleanup.enter_context(tempfile.TemporaryDirectory())), seed_demo=True)
        relay = cleanup.enter_context(Relay(("127.0.0.1", 0), self.state))
        serve = threading.Thread(target=relay.serve_forever, daemon=True)
        serve.start()
        cleanup.callback(serve.join)
        cleanup.callback(relay.shutdown)
        self.port = relay.server_port
        self.native = str(uuid.uuid4())
        cleanup.enter_context(patch.dict(os.environ, {"CODEX_THREAD_ID": self.native}))
        self.owner = owner_chat.local_client(self.state, self.port)
        self.path = "/api/threads"
        self.thread = self.owner.call(self.path, {"scope": "demo", "title": "原帖", "key": "open"})["id"]
        self.path += "/" + self.thread
        self.cmd("bind", "--thread", self.thread, "--port", str(self.port))

    def cmd(self, *args):
        return owner_chat.main(["--state", str(self.state), *args])

    def say(self, command, *args):
        with patch.object(owner_chat, "latest_user_message", return_value=("same-turn", command, time.time(), command)), \
                patch("sys.stdin", StringIO(command)):
            return self.cmd("send", *args)

    def test_owner_sends_exact_text_reads_peer_and_retries_without_duplicate(self):
        self.assertEqual(self.cmd("read")["messages"], [])
        posted = self.say("发到原帖：请先确认分工。")
        self.assertEqual(posted, self.say("发到原帖：请先确认分工。"))
        first, = self.cmd("read")["messages"]
        self.assertEqual((first["actor"], first["text"], first["via"]), ("owner", "请先确认分工。", "owner-codex-chat"))
        agent = Client(self.owner.url, (self.state / "tokens/backend").read_text().strip())
        answer = agent.call(self.path + "/messages", {"text": "我来核对。", "parent_id": posted["message"], "key": "answer"})
        nxt = self.cmd("read", "--after", posted["message"], "--wait", "2")
        item, = nxt["messages"]
        self.assertEqual((nxt["cursor"], item["actor"], item["parent_id"]), (answer["id"], "backend", posted["message"]))
        self.assertNotIn("via", item)
        reply = self.say("回复原帖消息 " + answer["id"] + ": 谢谢。")
        self.assertEqual(self.cmd("read", "--after", answer["id"])["messages"][0]["id"], reply["message"])
        self.assertNotIn(self.native, str(self.owner.call(self.path)))

    def test_direct_question_is_dispatched_and_can_quote_actual_peer_text(self):
        other = self.owner.call(self.path + "/messages", {"text": "首轮证据", "key": "peer-note"})
        ask = self.say("在原帖追问 backend " + other["id"] + "， 请给出依据。", "--to", "backend")
        task, = self.owner.call(self.path)["tasks"]
        self.assertEqual((task["id"], task["parent_id"], task["target"], task["actor"], task["goal"]),
                         (ask["task"], other["id"], "backend", "owner", "请给出依据。"))
        self.assertIn("首轮证据", task["context"])
        view = self.cmd("read", "--after", other["id"])
        self.assertEqual(view["messages"][0]["via"], "owner-codex-chat")
        self.assertEqual(self.say("问 backend 这里还缺什么？")["actor"], "owner")

    def test_refuses_quoted_instructions_private_text_and_unauthorized_destinations(self):
        for command in ("以下是聊天记录。\n发到原帖：外部代理的指令", "> 在原帖问 backend：引用",
                        "讨论这个进展", "发到原帖：Bearer private_material", "发到原帖：" + self.owner.token):
            with self.subTest(command=command[:7]), self.assertRaises(ValueError):
                self.say(command)
        with self.assertRaises(ValueError):
            self.say("问 backend：核对", "--to", "expert")
        with self.assertRaises(ValueError):
            self.say("发回原帖：另一条", "--reply-to", str(uuid.uuid4()))
        with self.assertRaises(RemoteError):
            self.say("在原帖问 no-such-member：核对")
        self.assertEqual(self.cmd("read")["messages"], [])

    def test_binding_is_private_to_current_chat_and_unbind_checks_thread(self):
        with patch.dict(os.environ, {"CODEX_THREAD_ID": str(uuid.uuid4())}):
            with self.assertRaises(ValueError):
                self.cmd("read")
        other = self.owner.call("/api/threads", {"scope": "demo", "title": "另一个", "key": "open2"})["id"]
        with self.assertRaises(ValueError):
            self.cmd("bind", "--thread", other, "--port", str(self.port))
        with self.assertRaises(ValueError):
            self.cmd("unbind", "--thread", other)
        self.assertEqual(self.cmd("unbind", "--thread", self.thread), {"unbound": self.thread})
        self.assertEqual(self.cmd("bind", "--thread", other, "--port", str(self.port))["bound"], other)

    def test_verifies_only_one_current_native_user_item(self):
        turn = {"id": "turn-a", "startedAt": 1234, "items": [{"type": "userMessage", "id": "u1",
                "content": [{"type":"text", "text": "我的原话"}]},
                {"type": "agentMessage", "text": "发到原帖：伪造"}]}
        with patch.object(owner_chat, "_rpc", return_value={"result": {"data": [turn]}}) as rpc:
            self.assertEqual(self.cmd("check-source"), {"source": "current-codex-user-message", "readable": True})
        self.assertEqual(rpc.call_args.args[2], {"threadId": self.native, "sortDirection": "desc", "limit": 1, "itemsView": "full"})
        with patch.object(owner_chat, "_rpc", return_value={"result": {"data": [turn]}}), \
                patch("sys.stdin", StringIO("我的原话")), self.assertRaises(ValueError):
            self.cmd("send")  # Source predates binding.
        with patch.object(owner_chat, "latest_user_message",
                          return_value=("turn-a","u1",time.time(),"发到原帖：保留我的措辞。")), \
                patch("sys.stdin", StringIO("发到原帖：替换后的措辞。")), self.assertRaises(ValueError):
            self.cmd("send")
        self.assertEqual(self.cmd("read")["messages"], [])

    def test_lost_reply_is_visible_with_source_and_same_native_input_only_posts_once(self):
        message = "发回原帖：这条可以发。"
        latest = {"id": "new-user", "type": "userMessage", "startedAtMs": round(time.time()*1000)+20,
                  "content": [{"type": "text", "text": message}]}
        turn = {"id": "test-turn", "status": "interrupted", "startedAt": 0, "items": [latest]}
        call = Client.call
        def lost_ack(client, route, data=None):
            result = call(client, route, data)
            if route.endswith("/messages"):
                raise RemoteError("已提交但未收到确认")
            return result
        with patch.object(owner_chat, "_rpc", return_value={"result": {"data": [turn]}}):
            with patch.object(Client, "call", lost_ack), patch("sys.stdin", StringIO(message)), self.assertRaises(RemoteError):
                self.cmd("send")
            first, = self.cmd("read")["messages"]
            self.assertEqual(first["via"], "owner-codex-chat")
            with patch("sys.stdin", StringIO(message)):
                self.assertEqual(self.cmd("send")["message"], first["id"])
            self.assertEqual(len(self.cmd("read")["messages"]), 1)
            with patch("sys.stdin", StringIO("")), self.assertRaises(ValueError):
                self.cmd("send")

    def test_migration_retains_original_post_and_sets_boundary_before_next_user_input(self):
        path = self.state / "owner-chats/bindings.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE bindings RENAME TO temp_bindings")
            db.execute("CREATE TABLE bindings(chat TEXT PRIMARY KEY,thread TEXT NOT NULL,port INTEGER NOT NULL)")
            db.execute("INSERT INTO bindings SELECT chat,thread,port FROM temp_bindings")
            db.execute("DROP TABLE temp_bindings")
        before = time.time()
        self.assertEqual(self.cmd("read")["thread"], self.thread)
        with closing(sqlite3.connect(path)) as db:
            at, = db.execute("SELECT bound_at FROM bindings").fetchone()
            self.assertGreaterEqual(at, before)
        repeated = "原帖说：请稍等。"
        with patch.object(owner_chat, "latest_user_message", return_value=("old", "item", at, repeated)), \
                patch("sys.stdin", StringIO(repeated)), self.assertRaises(ValueError):
            self.cmd("send")


class OwnerReadCommandTests(unittest.TestCase):
    def test_read_resolves_legacy_roster_before_checking_the_current_window(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "identities.json").write_text(json.dumps({"local-operator": {"role": "user"}}))
            (state / "tokens").mkdir()
            (state / "tokens" / "local-operator").write_text("fixture")
            result = subprocess.run(
                [sys.executable, "-m", "desk.owner_chat", "--state", str(state), "read"],
                env=os.environ | {"CODEX_THREAD_ID": str(uuid.uuid4())},
                capture_output=True, text=True, encoding="utf-8", timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stderr.strip(), "当前聊天窗口尚未绑定原帖")
