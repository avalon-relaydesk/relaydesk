import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from desk.feishu import Bridge, Config, FeishuTransport, event_handler, parse_command, single_consumer
from desk.store import Store
from desk.worker import Catalog, Journal, RemoteError, Worker


class RelayClient:
    def __init__(self, store, actor):
        self.store, self.actor = store, actor
        self.lose_dispatch = False

    def call(self, path, data=None):
        result = self.store.handle(self.actor, "GET" if data is None else "POST", path, data)
        if self.lose_dispatch and path.endswith("/tasks"):
            self.lose_dispatch = False
            raise RemoteError("simulated loss after commit")
        return result


class FeishuServer:
    def __init__(self):
        self.replies, self.patches = {}, []
        self.lose_reply = False

    def reply(self, source, content, key):
        message = (source, content, "om_card_" + source)
        assert self.replies.setdefault(key, message) == message
        if self.lose_reply:
            self.lose_reply = False
            raise OSError("simulated loss after send")
        return message[2]

    def patch(self, mid, content):
        self.patches.append((mid, json.loads(content)))


class FeishuTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = Config("cli_test", "synthetic", "ou_owner", ["oc_group"])
        identities = {
            name: {"role": role, "scopes": ["demo"]}
            for name, role in [("owner", "user"), ("backend", "agent"), ("expert", "agent")]
        }
        self.store = Store(self.root / "relay.sqlite", identities)
        self.relay = RelayClient(self.store, "owner")
        self.transport = FeishuServer()
        self.clock = 1000
        self.restart()

    def restart(self):
        self.bridge = Bridge(self.root, self.cfg, self.relay, self.transport, lambda: self.clock)

    def packet(self, text="读取测试项目版本", mid="om_one", sender="ou_owner", chat="oc_group", root=None):
        return {
            "schema": "2.0",
            "header": {"app_id": "cli_test", "event_id": "ev_" + mid, "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": sender}},
                "message": {
                    "message_id": mid,
                    "chat_id": chat,
                    "message_type": "text",
                    "content": json.dumps({"text": text}),
                    "root_id": root,
                    "thread_id": "omt_example",
                },
            },
        }

    def card_packet(self, value, card="om_card_om_one", chat="oc_group", who="ou_owner"):
        return {
            "schema": "2.0",
            "header": {"app_id": "cli_test", "event_id": "ev_card", "event_type": "card.action.trigger"},
            "event": {
                "context": {"open_message_id": card, "open_chat_id": chat},
                "operator": {"open_id": who},
                "action": {"value": value, "tag": "button"},
            },
        }

    def do_work(self):
        journal = Journal(self.root / "worker.sqlite", "backend", "local-test")
        self.addCleanup(journal.db.close)
        worker = Worker(
            RelayClient(self.store, "backend"),
            "backend",
            Catalog(Path(__file__).resolve().parents[1] / "fixtures/catalog.json"),
            journal,
        )
        worker.once()

    def test_full_loop_after_dropped_dispatch_and_dropped_send(self):
        pkt = self.packet()
        self.bridge.receive(pkt)
        self.bridge.receive(pkt)
        self.relay.lose_dispatch = True
        self.bridge.sync()
        self.clock += 12
        self.restart()
        self.transport.lose_reply = True
        self.bridge.sync()
        self.do_work()
        self.clock += 12
        self.restart()
        self.bridge.sync()
        self.bridge.sync()
        self.assertEqual(len(self.transport.replies), 1)
        self.assertEqual(len(self.transport.patches), 1)
        card_id, card = self.transport.patches[0]
        self.assertIn("0.1.0", json.dumps(card, ensure_ascii=False))
        row = self.bridge.trace("om_one")[0]
        self.assertEqual(row["card"], card_id)
        self.assertEqual(row["status"], "succeeded")
        self.assertTrue(row["claimed_at"] and row["finished_at"])
        thread = self.relay.call("/api/threads/" + row["thread"])
        self.assertEqual(len(thread["tasks"]), 1)
        self.assertEqual([m["kind"] for m in thread["messages"]].count("succeeded"), 1)
        self.assertEqual(self.bridge.trace(row["thread"]), self.bridge.trace(row["mid"]))

    def test_topic_continuation_and_unauthorized_member(self):
        self.bridge.receive(self.packet(sender="ou_other", mid="om_denied"))
        self.bridge.receive(self.packet(chat="oc_unlisted", mid="om_other"))
        self.bridge.sync()
        self.assertEqual(self.relay.call("/api/threads")["threads"], [])
        self.assertIn("未经绑定", self.bridge.trace("om_denied")[0]["reason"])
        self.assertEqual(self.transport.replies, {})
        self.bridge.receive(self.packet())
        self.bridge.receive(self.packet("派给 expert 读取测试项目版本", mid="om_two", root="om_one"))
        self.bridge.sync()
        first, second = [self.bridge.trace(mid)[0] for mid in ("om_one", "om_two")]
        self.assertEqual(first["thread"], second["thread"])
        self.assertNotEqual(first["task"], second["task"])

    def test_only_owner_bound_card_version_and_action_can_approve(self):
        self.bridge.receive(self.packet("审批派单 backend release v2 发布指定测试版本"))
        self.bridge.sync()
        _, content, card = next(iter(self.transport.replies.values()))
        value = json.loads(content)["elements"][-1]["actions"][0]["value"]
        for params in [{"who": "ou_other"}, {"chat": "oc_other"}, {"card": "om_other"}]:
            self.assertFalse(self.bridge.decide(self.card_packet(value, **params))[0])
        for item in [{"task": "other"}, {"version": "v1"}, {"action": "permission"}, {"decision": "old"}]:
            self.assertFalse(self.bridge.decide(self.card_packet(value | item))[0])
        self.assertTrue(self.bridge.decide(self.card_packet(value))[0])
        self.assertTrue(self.bridge.decide(self.card_packet(value))[0])
        self.assertFalse(self.bridge.decide(self.card_packet(value | {"approve": False}))[0])
        self.restart()
        self.bridge.sync()
        self.assertEqual(self.bridge.trace(card)[0]["status"], "queued")
        thread = self.relay.call("/api/threads/" + self.bridge.row("om_one")["thread"])
        self.assertEqual(sum(m["kind"] == "approved" for m in thread["messages"]), 1)

    def test_version_changed_after_click_does_not_apply(self):
        self.bridge.receive(self.packet("审批派单 backend release v2 发布指定测试版本"))
        self.bridge.sync()
        _, content, _ = next(iter(self.transport.replies.values()))
        value = json.loads(content)["elements"][-1]["actions"][0]["value"]
        self.bridge.decide(self.card_packet(value))
        self.relay.call(
            "/api/tasks/" + value["task"] + "/decision",
            {"key": "web-reject", "action": "release", "version": "v2", "approve": False},
        )
        self.bridge.sync()
        self.assertEqual(self.bridge.trace("om_one")[0]["status"], "failed")
        with self.bridge.db() as db:
            self.assertEqual(db.execute("SELECT state FROM clicks").fetchone()[0], "rejected")

    def test_ambiguous_reply_outside_dedup_window_is_held(self):
        self.bridge.receive(self.packet())
        self.transport.lose_reply = True
        self.bridge.sync()
        self.clock += 4000
        self.restart()
        self.bridge.sync()
        self.assertIn("结果不明", self.bridge.trace("om_one")[0]["last_error"])
        self.assertEqual(len(self.transport.replies), 1)

    def test_collaboration_replies_to_original_card_only(self):
        self.bridge.receive(self.packet("会商 backend expert 怎么取舍？"))
        self.bridge.sync()
        initial = self.bridge.trace("om_one")[0]
        self.assertEqual(initial["status"], "waiting_peer")
        self.assertEqual(len(self.relay.call("/api/threads/" + initial["thread"])["tasks"]), 3)
        for who, answer in [
            ("backend", "有什么约束？"),
            ("expert", "需要离线可读。"),
            ("backend", "采用本地缓存。"),
        ]:
            client = RelayClient(self.store, who)
            task = client.call("/api/claim", {})["task"]
            for state, body in [("running", "处理中"), ("succeeded", answer)]:
                client.call(
                    "/api/tasks/" + task["id"] + "/events",
                    {
                        "lease": task["lease"],
                        "key": task["id"] + state,
                        "text": body,
                        "status": state,
                        "details": {"conclusion": body},
                    },
                )
            self.bridge.sync()
        self.assertEqual(len(self.transport.replies), 1)
        self.assertIn("采用本地缓存", json.dumps(self.transport.patches[-1], ensure_ascii=False))
        self.assertEqual(self.bridge.trace("om_one")[0]["status"], "succeeded")
        self.assertEqual(parse_command("今天看哪个方案", self.cfg)["mode"], "question")
        natural = parse_command("让后端 Codex 和 Expert 一起核对这个接口", self.cfg)
        self.assertEqual((natural["target"], natural["peer"], natural["goal"]),
                         ("backend", "expert", "核对这个接口"))
        self.assertEqual(parse_command("Expert 和 Codex 有什么区别？", self.cfg)["mode"], "question")

    def test_private_material_cannot_be_forwarded_to_the_central_thread(self):
        self.bridge.receive(self.packet("派给 backend 阅读 /home/private/report.txt"))
        self.bridge.sync()
        self.assertEqual(self.relay.call("/api/threads")["threads"], [])
        self.assertNotIn("/home/private", str(self.transport.replies))
        self.assertIsNone(self.bridge.row("om_one")["cmd"])

    def test_single_consumer_even_for_distinct_state_directories(self):
        with single_consumer("cli_locktest"):
            with self.assertRaises(ValueError):
                with single_consumer("cli_locktest"):
                    pass

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional official SDK")
    def test_official_sdk_event_dispatch_and_requests_offline(self):
        handler = event_handler(self.bridge)
        handler._do_without_validation(json.dumps(self.packet("审批派单 backend release v2 更新")).encode())
        self.bridge.sync()
        _, content, card = next(iter(self.transport.replies.values()))
        value = json.loads(content)["elements"][-1]["actions"][0]["value"]
        response = handler._do_without_validation(json.dumps(self.card_packet(value)).encode())
        self.assertEqual(response.toast.type, "info")
        transport = FeishuTransport(self.cfg)
        endpoint = Mock()
        transport.client.im.v1.message = endpoint
        endpoint.reply.return_value = SimpleNamespace(
            success=lambda: True, data=SimpleNamespace(message_id=card)
        )
        self.assertEqual(transport.reply("om_one", content, "test-uuid"), card)
        request = endpoint.reply.call_args.args[0]
        self.assertTrue(request.request_body.reply_in_thread)
        self.assertEqual(request.request_body.uuid, "test-uuid")
        transport.patch(card, content)
        self.assertEqual(endpoint.patch.call_args.args[0].request_body.content, content)


class FeishuSlashCommandTests(unittest.TestCase):
    def setUp(self):
        from desk.admin import init
        from desk.server import Relay
        from desk.worker import Client
        import threading

        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = init(self.root / ".relay", seed_demo=True)
        self.relay_server = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay_server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.relay_server.server_close)
        self.addCleanup(self.relay_server.shutdown)
        url = f"http://127.0.0.1:{self.relay_server.server_port}"
        self.owner_client = Client(url, (self.state / "tokens/owner").read_text(encoding="utf-8").strip())
        self.backend_client = Client(url, (self.state / "tokens/backend").read_text(encoding="utf-8").strip())
        self.cfg = Config("cli_slash", "synthetic", "ou_owner", ["oc_group"])
        self.transport = FeishuServer()
        self.clock = 2000
        self.bridge = Bridge(self.root, self.cfg, self.owner_client, self.transport, lambda: self.clock)

    def _pkt(self, text, mid, sender="ou_owner", chat="oc_group"):
        return {
            "schema": "2.0",
            "header": {"app_id": "cli_slash", "event_id": "ev_" + mid, "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": sender}},
                "message": {
                    "message_id": mid,
                    "chat_id": chat,
                    "message_type": "text",
                    "content": json.dumps({"text": text}),
                    "root_id": None,
                    "thread_id": "omt_slash",
                },
            },
        }

    def test_parse_rt_and_handoff_commands(self):
        self.assertEqual(parse_command("/rt", self.cfg)["command"], "rt_list")
        self.assertEqual(parse_command("/rt all", self.cfg)["status"], "all")
        interject = parse_command("/rt interject abcd1234 请优先确认边界条件", self.cfg)
        self.assertEqual(interject["command"], "rt_interject")
        self.assertEqual(interject["id_prefix"], "abcd1234")
        self.assertEqual(interject["text"], "请优先确认边界条件")
        self.assertEqual(parse_command("/handoff", self.cfg), {"command": "handoff_list", "project": None, "goal": "/handoff"})
        self.assertEqual(parse_command("/handoff avalon-ui", self.cfg)["project"], "avalon-ui")
        for bad in ("/rt interject", "/rt interject x hi", "/rt unknown", "/handoff a b",
                    "/rt interject abcd1234 /home/private/secret.txt"):
            with self.assertRaises(ValueError):
                parse_command(bad, self.cfg)

    def test_rt_list_interject_and_handoff_list_end_to_end(self):
        # Empty state works cleanly.
        self.bridge.receive(self._pkt("/rt", "om_rt_empty"))
        self.bridge.receive(self._pkt("/handoff", "om_hf_empty"))
        self.bridge.sync()
        cards = [json.loads(c) for _, c, _ in self.transport.replies.values()]
        self.assertTrue(any("没有开放中" in json.dumps(c, ensure_ascii=False) for c in cards))
        self.assertTrue(any("没有进行中" in json.dumps(c, ensure_ascii=False) for c in cards))

        # Create a live roundtable and two structured handoffs (one active, one finished).
        rt = self.owner_client.call("/api/roundtables", {
            "topic": "评估统一 MCP HTTP 接口方案",
            "participants": ["backend", "expert"],
        })
        prefix = rt["id"][:8]

        h_active = self.backend_client.call("/api/handoffs", {
            "to_actor": "expert",
            "project": "avalon-core",
            "goal": "接手验证 Streamable HTTP",
            "gave": [{"kind": "status", "summary": "服务端已起"}],
            "withheld": [],
            "key": "fs-h1",
        })
        h_done = self.backend_client.call("/api/handoffs", {
            "to_actor": "expert",
            "project": "old-task",
            "goal": "历史已完结交接",
            "gave": [{"kind": "status", "summary": "完成"}],
            "withheld": [],
            "key": "fs-h2",
        })
        self.owner_client.call(f"/api/handoffs/{h_done['id']}/finish", {
            "summary": "已结单", "key": "fs-h2-done",
        })

        # Non-owner cannot trigger /rt interject.
        self.bridge.receive(self._pkt(f"/rt interject {prefix} 非法插话", "om_rt_denied", sender="ou_intruder"))
        self.bridge.sync()
        self.assertEqual(len(self.owner_client.call(f"/api/roundtables/{rt['id']}")["turns"]), 0)

        # Owner lists open roundtables via /rt.
        self.bridge.receive(self._pkt("/rt", "om_rt_list"))
        self.bridge.sync()
        rt_list_card = next(json.loads(c) for src, c, _ in self.transport.replies.values() if src == "om_rt_list")
        rt_list_text = json.dumps(rt_list_card, ensure_ascii=False)
        self.assertIn(prefix, rt_list_text)
        self.assertIn("评估统一 MCP HTTP 接口方案", rt_list_text)

        # Owner steers roundtable via /rt interject <prefix> <text>, with dropped-reply retry idempotency.
        self.bridge.receive(self._pkt(f"/rt interject {prefix} 请聚焦零密钥约束与向后兼容", "om_rt_steer"))
        self.transport.lose_reply = True
        self.bridge.sync()
        self.clock += 12
        self.bridge.sync()
        detail = self.owner_client.call(f"/api/roundtables/{rt['id']}")
        self.assertEqual(len(detail["turns"]), 1)
        self.assertEqual(detail["turns"][0]["stance"], "moderation")
        self.assertIn("零密钥约束", detail["turns"][0]["text"])

        # Unknown prefix reports cleanly without erroring out.
        self.bridge.receive(self._pkt("/rt interject 00000000 测试未命中", "om_rt_miss"))
        self.bridge.sync()
        miss_card = next(json.loads(c) for src, c, _ in self.transport.replies.values() if src == "om_rt_miss")
        self.assertIn("未找到", json.dumps(miss_card, ensure_ascii=False))

        # Owner lists active structured handoffs via /handoff (omits completed handoff).
        self.bridge.receive(self._pkt("/handoff", "om_hf_list"))
        self.bridge.sync()
        hf_card = next(json.loads(c) for src, c, _ in self.transport.replies.values() if src == "om_hf_list")
        hf_text = json.dumps(hf_card, ensure_ascii=False)
        self.assertIn(h_active["id"][:8], hf_text)
        self.assertIn("avalon-core", hf_text)
        self.assertNotIn("old-task", hf_text)
