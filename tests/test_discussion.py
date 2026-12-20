import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from desk.discussion import magpie_reply, public_material
from desk.store import Fault, Store
from desk.worker import Catalog, Journal, Worker


class LocalClient:
    def __init__(self, store, actor):
        self.store, self.actor = store, actor

    def call(self, path, data=None):
        return self.store.handle(self.actor, "GET" if data is None else "POST", path, data)


class DiscussionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        identities = {a: {"role": "user" if a == "owner" else "agent", "scopes": ["demo"]}
                      for a in ("owner", "backend", "expert")}
        self.store = Store(self.root / "store.sqlite", identities)
        self.owner = LocalClient(self.store, "owner")
        tid = self.owner.call("/api/threads", {"key": "create", "scope": "demo", "title": "测试"})["id"]
        self.path = "/api/threads/" + tid
        self.request = dict(peer="expert", target="backend", goal="核对版本", hint="relay-sample",
                            action="inspect", version="v1", acceptance="给出依据", key="dispatch")
        self.catalog = Catalog(Path(__file__).resolve().parents[1] / "fixtures/catalog.json")

    def dispatch(self, **overrides):
        return self.owner.call(self.path + "/tasks", dict(self.request, **overrides))["id"]

    def worker(self, actor):
        journal = Journal(self.root / (actor + ".db"), actor, "local")
        self.addCleanup(journal.db.close)
        return Worker(LocalClient(self.store, actor), actor, self.catalog, journal)

    def test_offline_peer_replay_and_causal_summary(self):
        tid = self.dispatch()
        self.assertEqual(self.dispatch(), tid)
        a, b = self.worker("backend"), self.worker("expert")
        self.assertFalse(b.once())
        self.assertTrue(a.once())
        self.assertFalse(a.once())
        self.assertTrue(b.once())
        self.assertFalse(b.once())
        self.assertTrue(a.once())
        self.assertFalse(a.once())
        snapshot = self.owner.call(self.path)
        finals = [m for m in snapshot["messages"] if m["kind"] == "succeeded"]
        self.assertEqual([m["actor"] for m in finals], ["backend", "expert", "backend"])
        self.assertEqual(finals[-1]["task_id"], tid)
        self.assertIn(finals[1]["text"], finals[-1]["text"])
        question = next(t for t in snapshot["tasks"] if t["discussion"]["stage"] == "answer")
        self.assertEqual(question["discussion"]["question"], finals[0]["text"])
        self.assertEqual(len(snapshot["tasks"]), 3)
        for t in snapshot["tasks"]:
            self.assertEqual(t["status"], "succeeded")

    def test_missing_peer_project_closes_root(self):
        tid = self.dispatch()
        self.worker("backend").once()
        peer = self.worker("expert")
        peer.catalog.projects = []
        self.assertTrue(peer.once())
        view = self.owner.call(self.path)
        root = next(t for t in view["tasks"] if t["id"] == tid)
        self.assertEqual(root["status"], "failed")
        self.assertIsNotNone(root["finished_at"])

    def test_custom_responder_cannot_forward_private_material(self):
        self.dispatch()
        agent = LocalClient(self.store, "backend")
        task = agent.call("/api/claim", {})["task"]
        route = "/api/tasks/" + task["id"] + "/events"
        env = {"key": "started", "lease": task["lease"], "status": "running", "text": "正在提问"}
        agent.call(route, env)
        with self.assertRaises(Fault) as fault:
            agent.call(route, dict(env, key="unsafe", status="succeeded", details={"note": "/home/test/private/key"}))
        self.assertEqual(fault.exception.status, 400)
        self.assertFalse(LocalClient(self.store, "expert").call("/api/claim", {})["task"])
        self.assertNotIn("private/key", json.dumps(self.owner.call(self.path)))

    def test_restricted_dispatch_is_atomic_and_untrusted_messages_do_not_start_work(self):
        for override in (dict(peer="backend"), dict(peer="ghost"), dict(action="release")):
            with self.assertRaises(Fault):
                self.dispatch(**override)
        self.store.max_tasks = 2
        with self.assertRaises(Fault):
            self.dispatch()
        self.owner.call(self.path + "/messages", {"text": "请互相问答", "target": "backend", "key": "chat"})
        self.assertEqual(self.owner.call(self.path)["tasks"], [])

    def test_stale_same_version_card_cannot_approve(self):
        tid = self.dispatch(peer="", action="release")
        body = dict(key="approval", action="release", version="v1", approve=True, decision_id="old")
        with self.assertRaises(Fault) as caught:
            self.owner.call(f"/api/tasks/{tid}/decision", body)
        self.assertEqual(caught.exception.status, 409)
        body["decision_id"] = self.owner.call(self.path)["messages"][-1]["id"]
        self.assertEqual(self.owner.call(f"/api/tasks/{tid}/decision", body)["status"], "queued")

    def test_direct_question_and_public_file_selection(self):
        self.dispatch(peer="", mode="question")
        worker = self.worker("backend")
        worker.once()
        self.assertEqual([t["status"] for t in self.owner.call(self.path)["tasks"]], ["succeeded"])
        project = self.catalog.projects[0]
        self.assertEqual(json.loads(public_material(project)[0]["text"])["name"], "relay-sample")
        self.dispatch(peer="", mode="question", key="follow-up")
        held = worker.client.call("/api/claim", {"instance": worker.journal.instance})["task"]
        self.assertIn("0.1.0", held["discussion"]["history"][0]["reply"])

    def test_magpie_text_uses_compatible_local_gateway_and_has_no_tools(self):
        with patch("desk.discussion.request.build_opener") as opener:
            call = opener.return_value.open
            call.return_value.__enter__.return_value.read.return_value = json.dumps(
                {"choices": [{"message": {"content": "回帖内容"}, "finish_reason": "stop"}]}).encode()
            self.assertEqual(magpie_reply("group/test", "合成问题"), "回帖内容")
            req = call.call_args.args[0]
            self.assertEqual(req.full_url, "http://127.0.0.1:3425/v1/chat/completions")
            data = json.loads(req.data)
            self.assertEqual(data["model"], "group/test")
            self.assertNotIn("tools", data)
