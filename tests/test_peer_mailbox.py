from contextlib import closing, nullcontext
import json
import os
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from desk import chat_window, pair_client, peer_mailbox
from desk.cloud_actor import Mailbox
from desk.cloud_worker import withdraw_mailbox
from desk.store import Fault
from desk.worker import RemoteError
from tests import test_peer_links as link_fixture


class DeviceClient:
    def __init__(self, relay, actor, token):
        self.server = relay
        self.actor = actor
        self.token = token
        self.url = "https://unit.invalid"
        self.lose_reply = False
        self.lose_take = False

    def call(self, path, data=None):
        try:
            reply = self.server.paired_request("GET" if data is None else "POST", path, data or {},
                                               "Bearer " + self.token, "test-device")
        except Fault as error:
            raise RemoteError("relay", error.status) from error
        if self.lose_take and path.endswith("/take"):
            self.lose_take = False
            raise RemoteError("lost claim acknowledgement")
        if self.lose_reply and path.endswith("/answer"):
            self.lose_reply = False
            raise RemoteError("lost acknowledgement")
        return reply


class PeerMailTests(unittest.TestCase):
    def setUp(self):
        self.net = link_fixture.LinkTests()
        self.net.setUp()
        self.addCleanup(self.net.doCleanups)
        self.members = {}
        self.window = {}
        for actor in ("agent-a", "agent-b"):
            root = self.net.state / actor
            root.mkdir(mode=0o700)
            home, box = root / "device", root / "mailbox"
            pair_client.private_directory(home)
            (home / "device.json").write_text(json.dumps({"actor": actor, "device": "synthetic-device"}))
            grant = {"actor": actor, "device_until": time.time() + 500}
            client = DeviceClient(self.net.server, actor, self.net.tokens[actor])
            self.members[actor] = (client, grant, home, box)
            self.window[actor] = str(uuid4())

    def cmd(self, actor, *args):
        _, _, home, box = self.members[actor]
        with patch.dict(os.environ, {"CODEX_THREAD_ID": self.window[actor]}):
            return chat_window.main(["--actor", actor, "--home", str(home), "--mailbox", str(box), *args])

    def poll(self, actor):
        peer_mailbox.poll(*self.members[actor])

    def test_reciprocal_tasks_multi_inbox_no_duplicate_and_lost_ack(self):
        a, b = self.members
        parent = self.net.device(b, "message", text="上一句原文", key="note")
        one = self.net.device(a, "dispatch", text="第一项请求", key="one", parent_id=parent["id"])["task_id"]
        two = self.net.device(a, "dispatch", text="第二项请求", key="two")["task_id"]
        reverse = self.net.device(b, "dispatch", text="另一方向", key="reverse")["task_id"]
        for actor in (a,b):
            self.poll(actor)
            self.cmd(actor, "bind", "--post", self.net.thread)
        self.assertEqual([i["task"] for i in self.cmd(a, "next")["requests"]], [reverse])
        view = {i["task"]: i["prompt"] for i in self.cmd(b, "next")["requests"]}
        self.assertEqual(set(view), {one, two})
        self.assertIn("上一句原文",view[one])
        for actor,task,answer in [(a,reverse,"甲的原文"),(b,one,"  乙的原文\n"),(b,two,"第二项答复")]:
            self.cmd(actor, "reply", "--task", task, "--text", answer)
        self.members[b][0].lose_reply = True
        with self.assertRaises(RemoteError):
            self.poll(b)
        for actor in (b,a,b):
            self.poll(actor)
        for actor in (a,b):
            self.assertEqual(self.cmd(actor,"next")["requests"],[])
        feed = self.net.device(a,"inbox")["messages"]
        completed = {m["task_id"]: m["text"] for m in feed if m["kind"]=="succeeded"}
        self.assertEqual(completed,{one:"  乙的原文\n",two:"第二项答复",reverse:"甲的原文"})
        device_receipt = self.cmd(b, "receipt", "--task", one)
        self.assertEqual(device_receipt["text"], completed[one])
        self.assertEqual(device_receipt["relay_receipt"]["id"],
                         next(m["id"] for m in feed if m["task_id"] == one and m["kind"] == "succeeded"))
        for tid in (one,two,reverse):
            self.assertEqual(sum(m["task_id"]==tid and m["kind"]=="accepted" for m in feed),1)
            self.assertEqual(sum(m["task_id"]==tid and m["kind"]=="succeeded" for m in feed),1)

    def test_closure_and_device_denial_withdraw_only_the_bridge_challenge(self):
        a,b=self.members
        tid=self.net.device(a,"dispatch",text="等待回答",key="one")["task_id"]
        self.poll(b)
        client,grant,home,folder=self.members[b]
        self.cmd(b,"bind","--post",self.net.thread)
        self.cmd(b,"next")
        self.cmd(b,"reply","--task",tid,"--text","撤回前仅存本机的答复")
        self.net.close()
        self.poll(b)
        self.assertFalse((folder/"requests"/(tid+".json")).exists())
        self.assertTrue((folder/"replies"/(tid+".json")).is_file())
        self.assertEqual(self.cmd(b,"receipt","--task",tid)["text"],"撤回前仅存本机的答复")
        with closing(self.net.server.store._connect()) as db:
            self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0], "failed")
        withdraw_mailbox(home,folder)

    def test_lost_take_does_not_starve_other_jobs_and_revocation_withdraws_files(self):
        a, b = self.members
        first = self.net.device(a, "dispatch", text="第一项", key="one")["task_id"]
        second = self.net.device(a, "dispatch", text="第二项", key="two")["task_id"]
        client, _, home, folder = self.members[b]
        client.lose_take = True
        with self.assertRaises(RemoteError):
            self.poll(b)
        box = Mailbox(folder, b)
        self.assertEqual([r["task"] for r in box.pending()], [second])
        self.poll(b)
        self.assertEqual({r["task"] for r in box.pending()}, {first, second})
        self.net.registry.revoke(b)
        withdraw_mailbox(home, folder)
        self.assertEqual(box.pending(), [])
        feed = self.net.server.store.handle(self.net.server.store.owner_id, "GET", "/api/threads/" + self.net.thread)
        self.assertEqual(sum(m["kind"] == "accepted" and m["task_id"] == first for m in feed["messages"]), 1)
        self.assertFalse(any(m["kind"] == "succeeded" for m in feed["messages"]))

    def test_legacy_relay_and_normal_watcher_entry_point(self):
        a,b=self.members
        tid=self.net.device(a,"dispatch",text="正常启动器轮询",key="one")["task_id"]
        client,grant,home,box=self.members[b]
        class Old:
            def call(self, path):
                raise RemoteError("older relay",404)
        peer_mailbox.poll(Old(),grant,home,box)
        self.assertFalse((home/"peer-mailbox.sqlite").exists())
        grant.update(task="existing", thread=self.net.thread, access_until=grant["device_until"])
        opts=SimpleNamespace(operation="run", watch=True, adapter="mailbox", mailbox=box, package=home, poll=5)
        class StopTest(Exception):
            pass
        with patch.object(pair_client,"connect",return_value=(client,grant)), \
             patch.object(pair_client,"worker_owner",return_value=nullcontext()), \
             patch.object(pair_client,"self_check",return_value={"id":"existing","status":"waiting_peer"}), \
             patch.object(pair_client.time,"sleep",side_effect=StopTest),self.assertRaises(StopTest):
            pair_client.serve_device(opts,home,None)
        self.assertEqual([r["task"] for r in Mailbox(box,b).pending()],[tid])
