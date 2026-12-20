"""Validate active-turn delivery with a synthetic daemon only."""
from contextlib import nullcontext
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from desk.turn_guidance import notify_pending, steer_notice


class ActiveTurnTests(TestCase):
    def setUp(self):
        self.cwd = Path.cwd()
        self.hid, self.session, self.turn = str(uuid4()), str(uuid4()), "turn_demo"
        self.current = {"cwd": str(self.cwd), "id": self.session, "ephemeral": False,
                        "archived": False, "status": {"type": "active"}}
        self.agent = Mock(actor="frontend")
        self.packet = {"id": self.hid, "project": "sample", "to_actor": "frontend", "status": "taken",
                       "guidance": [{"id": str(uuid4()), "text": "private sample", "acknowledged_at": None}]}
        self.agent.call.return_value = self.packet
        self.rpc = Mock()
        self.channel = self.enterContext(patch("desk.turn_guidance.native_wake.daemon_channel",
                                               return_value=nullcontext(self.rpc)))
        self.seen = set()

    def check(self):
        return notify_pending(self.agent, self.cwd, self.session, self.turn, self.hid, "sample", self.seen)

    def test_exact_turn_once_no_body_no_ack_no_queue(self):
        self.rpc.side_effect = [{"result": {"thread": self.current}}, {"result": {"turnId": self.turn}}]
        self.assertEqual(self.check(), "accepted")
        self.assertEqual(self.check(), "waiting")
        self.channel.assert_called_once()
        self.assertEqual([c.args[0] for c in self.rpc.call_args_list], ["thread/read", "turn/steer"])
        self.assertFalse(self.rpc.call_args_list[0].args[1]["includeTurns"])
        command = self.rpc.call_args_list[1].args[1]
        self.assertEqual(command["threadId"], self.session)
        self.assertEqual(command["expectedTurnId"], self.turn)
        self.assertEqual(set(command), {"threadId", "expectedTurnId", "input"})
        self.assertIn(self.hid, command["input"][0]["text"])
        self.assertNotIn("private sample", str(command))
        self.assertEqual({c.args[0] for c in self.agent.call.call_args_list}, {"handoff_read"})

    def test_inactive_or_mismatched_binding_never_steers(self):
        for change in ({"id": str(uuid4())}, {"to_actor": "other"}, {"project": "other"},
                       {"status": "open"}, {"status": "completed"}, {"archived": True}):
            self.agent.call.return_value = self.packet | change
            self.assertEqual(self.check(), "inactive")
        self.channel.assert_not_called()
        for change in ({"status": {"type": "idle"}}, {"archived": True}, {"id": str(uuid4())},
                       {"ephemeral": True}, {"canAcceptDirectInput": False}, {"cwd": str(self.cwd.parent)}):
            self.rpc.reset_mock()
            self.rpc.return_value = {"result": {"thread": self.current | change}}
            self.assertEqual(steer_notice(self.rpc, self.cwd, self.session, self.turn, self.hid), "unavailable")
            self.rpc.assert_called_once_with("thread/read", {"threadId": self.session, "includeTurns": False})

    def test_changed_or_unconfirmed_turn_never_queues_or_starts_another(self):
        for result, state in (({"error": {"code": -32602}}, "refused"),
                              ({"result": {"turnId": "another"}}, "unknown")):
            self.seen.clear()
            self.rpc.reset_mock()
            self.rpc.side_effect = [{"result": {"thread": self.current}}, result]
            self.assertEqual(self.check(), state)
            self.assertEqual(self.check(), "waiting")
            self.assertEqual(self.rpc.call_count, 2)
