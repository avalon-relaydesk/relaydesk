from pathlib import Path
import unittest
import uuid
from unittest.mock import patch

from desk.cloud_actor import MailboxError
from desk.peer_mcp import PeerAccess, TOOLS


class PeerMCPTests(unittest.TestCase):
    def setUp(self):
        self.link = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        self.device = PeerAccess(Path("/device"), Path("/bundle"), "reader", self.link)

    def test_scope_discovery_and_explicit_parameters(self):
        with patch("desk.peer_chat.link_call", return_value={"links": [
                {"id": self.link, "peer": "peer-a"}, {"id": self.other, "peer": "peer-b"}]}) as call:
            self.assertEqual(self.device.call("peer_contacts", {}), {"links": [{"id": self.link, "peer": "peer-a"}]})
            call.assert_called_once_with(self.device.home, self.device.package, "reader", "", None)
        with patch("desk.peer_chat.link_call") as call:
            payload = {"link": self.link, "text": "请核对公开版号", "key": "dispatch-once"}
            self.device.call("peer_dispatch", payload)
            call.assert_called_once_with(self.device.home, self.device.package, "reader", f"/{self.link}/dispatch",
                                         {"key": "dispatch-once", "text": "请核对公开版号"})
            for name, args in (("peer_dispatch", payload | {"actor": "other"}),
                               ("peer_answer", payload), ("peer_inbox", {"link": self.link, "after": True}),
                               ("peer_inbox", {"link": self.other}), ("peer_inbox", {"link": "../other"}),
                               ("peer_dispatch", payload | {"text": "Bearer private-material"}),
                               ("peer_contacts", {"home": "/other"})):
                with self.assertRaises(MailboxError):
                    self.device.call(name, args)
            self.assertEqual(call.call_count, 1)

    def test_take_and_answer_with_same_scoped_endpoint(self):
        task = str(uuid.uuid4())
        with patch("desk.peer_chat.link_call", return_value={"lease": "example"}) as call:
            taken = self.device.call("peer_take", {"link": self.link, "task_id": task, "key": "take-one"})
            self.device.call("peer_answer", {"link": self.link, "task_id": task, "lease": taken["lease"],
                                            "key": "finish-one", "text": "已经核对。"})
            self.assertEqual(call.call_args.args[-2:], (f"/{self.link}/answer", {
                "task_id": task, "lease": "example", "key": "finish-one", "text": "已经核对。"}))
        self.assertEqual(len({t["name"] for t in TOOLS}), 6)
