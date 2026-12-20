import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from desk.store import Fault, Store


class BoundIdentityTests(unittest.TestCase):
    agent = "frontend-lan"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.identities = {
            "owner": {"role": "user", "scopes": ["lan"]},
            self.agent: {"role": "agent", "scopes": ["lan"]},
            "other": {"role": "agent", "scopes": ["lan"]},
        }
        self.store = Store(Path(temp.name) / "relay.sqlite", self.identities)
        self.thread = self.thread_for("Windows test")
        self.other_thread = self.thread_for("Other test")
        self.other_job = self.job(self.other_thread)
        self.sibling = self.job(self.thread)
        self.bound = self.job(self.thread)
        self.bind(self.bound, self.thread)

    def post(self, actor, path, **data):
        data.setdefault("key", str(uuid4()))
        return self.store.handle(actor, "POST", path, data)

    def thread_for(self, title):
        return self.post("owner", "/api/threads", title=title, scope="lan")["id"]

    def job(self, thread, target=None):
        return self.post("owner", f"/api/threads/{thread}/tasks", target=target or self.agent,
                         goal="读取测试项目版本", hint="sample", context="只读版本核验",
                         acceptance="返回版本", action="inspect", version="v1")

    def bind(self, job, thread):
        self.identities[self.agent]["bound_task"] = {"id": job["id"], "thread_id": thread}

    def expect_fault(self, code, callback, /, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            callback(*args, **kwargs)
        self.assertEqual(caught.exception.status, code)

    def claim(self):
        return self.store.handle(self.agent, "POST", "/api/claim")["task"]

    def test_only_bound_delivery_and_human_reply(self):
        claim = self.claim()
        self.assertEqual(claim["id"], self.bound["id"])
        self.assertEqual(claim["thread_id"], self.thread)
        task = "/api/tasks/" + claim["id"]
        self.post(self.agent, task + "/renew", lease=claim["lease"])
        self.post(self.agent, task + "/events", lease=claim["lease"], status="running", text="已定位")
        finish = dict(lease=claim["lease"], status="succeeded", text="版本为 0.1.0", key="result")
        result = self.post(self.agent, task + "/events", **finish)
        self.assertEqual(result, self.post(self.agent, task + "/events", **finish))
        self.assertIsNone(self.claim())

        path = f"/api/threads/{self.thread}"
        self.post(self.agent, path + "/messages", target="owner", text="项目栏待验收",
                  parent_id=result["id"])
        snapshot = self.store.handle(self.agent, "GET", path)
        self.assertEqual([m["kind"] for m in snapshot["messages"]],
                         ["dispatch", "accepted", "running", "succeeded", "chat"])
        self.assertEqual([t["id"] for t in snapshot["tasks"]], [claim["id"]])
        self.assertEqual(snapshot["messages"][-1]["target"], "owner")
        self.assertEqual(snapshot["messages"][-1]["actor"], self.agent)
        self.assertEqual(snapshot["messages"][-1]["task_id"], claim["id"])

        listing = self.store.handle(self.agent, "GET", "/api/threads")
        self.assertEqual([t["id"] for t in listing["threads"]], [self.thread])
        full_view = self.store.handle("owner", "GET", path)
        self.assertEqual(len(full_view["tasks"]), 2)

    def test_cannot_leave_bound_thread_or_dispatch_any_task(self):
        claim = self.claim()
        self.expect_fault(403, self.store.handle, self.agent, "GET", "/api/threads/" + self.other_thread)
        for endpoint, payload in (
            ("/api/threads", {"title": "越权", "scope": "lan"}),
            (f"/api/threads/{self.other_thread}/messages", {"target": "owner", "text": "越权"}),
            (f"/api/threads/{self.thread}/tasks", {"parent_id": self.bound["message_id"], "lease": claim["lease"]}),
            (f"/api/tasks/{self.bound['id']}/clarify", {"hint": "sample"}),
            (f"/api/tasks/{self.bound['id']}/decision", {"approve": True, "action": "inspect", "version": "v1"}),
        ):
            with self.subTest(endpoint=endpoint):
                self.expect_fault(403, self.post, self.agent, endpoint, **payload)
        path = f"/api/threads/{self.thread}/messages"
        for target in ("other", self.agent, ""):
            self.expect_fault(403, self.post, self.agent, path, target=target, text="能收到吗")
        self.expect_fault(403, self.post, self.agent, path, text="广播")
        self.expect_fault(400, self.post, self.agent, path, target="owner", text="兄弟任务",
                          parent_id=self.sibling["message_id"])
        for job in (self.other_job, self.sibling):
            path = f"/api/tasks/{job['id']}"
            self.expect_fault(403, self.post, self.agent, path + "/renew", lease=claim["lease"])
            self.expect_fault(403, self.post, self.agent, path + "/events", lease=claim["lease"],
                              status="running", text="越权")

    def test_rebinding_precedes_idempotent_receipt_lookup(self):
        held = self.claim()
        path = f"/api/tasks/{held['id']}/events"
        running = {"lease": held["lease"], "status": "running", "text": "就绪", "key": "event-1"}
        self.post(self.agent, path, **running)
        chat = {"target": "owner", "text": "已接单", "key": "chat-1"}
        address = f"/api/threads/{self.thread}/messages"
        self.post(self.agent, address, **chat)
        self.bind(self.other_job, self.other_thread)
        self.expect_fault(403, self.post, self.agent, path, **running)
        self.expect_fault(403, self.post, self.agent, address, **chat)

    def test_exact_claim_is_limited_to_bound_assignment(self):
        for other in (self.sibling, self.other_job):
            self.expect_fault(403, self.post, self.agent, f"/api/tasks/{other['id']}/claim")
        held = self.post(self.agent, f"/api/tasks/{self.bound['id']}/claim")["task"]
        self.assertEqual(held["id"], self.bound["id"])
        self.assertIsNone(self.claim())

    def test_readonly_worker_cannot_replace_action_or_event_destination(self):
        held = self.claim()
        path = f"/api/tasks/{held['id']}/events"
        data = {"lease": held["lease"], "status": "decision", "text": "核查结果"}
        for action in ("permission", "release", "irreversible"):
            self.expect_fault(403, self.post, self.agent, path, **data, details={"action": action})
        self.expect_fault(403, self.post, self.agent, path, **data, details={"action": "product", "version": "v2"})
        for payload in (
            {"callback": "unused"},
            {"task_id": self.sibling["id"]},
            {"details": {"callback": "unused"}},
            {"details": {"task_id": self.sibling["id"]}},
            {"details": {"verification": {"task_id": self.sibling["id"]}}},
        ):
            self.expect_fault(400, self.post, self.agent, path, **data, **payload)
        self.post(self.agent, path, lease=held["lease"], status="running", text="已定位")
        request = dict(data, details={"action": "product", "version": "v1"}, key="unknown")
        receipt = self.post(self.agent, path, **request)
        self.assertEqual(receipt, self.post(self.agent, path, **request))
        self.assertIsNone(self.claim())
        self.post("owner", f"/api/tasks/{held['id']}/decision", action="product", version="v1", approve=True)
        closing = self.claim()
        self.assertEqual(closing["id"], held["id"])
        self.expect_fault(403, self.post, self.agent, path, lease=closing["lease"], status="running", text="执行")
        self.post(self.agent, path, lease=closing["lease"], status="failed", text="经确认以未知关闭")

    def test_mismatched_assignment_project_and_invalid_configuration(self):
        other_agent_job = self.job(self.thread, "other")
        for job, thread in ((self.bound, self.other_thread), (other_agent_job, self.thread)):
            self.bind(job, thread)
            self.assertIsNone(self.claim())
            self.expect_fault(403, self.store.handle, self.agent, "GET", f"/api/threads/{thread}")
            self.expect_fault(403, self.store.handle, self.agent, "GET", "/api/threads")
        self.bind(self.bound, self.thread)
        self.identities[self.agent]["scopes"] = []
        self.assertIsNone(self.claim())
        self.expect_fault(403, self.store.handle, self.agent, "GET", f"/api/threads/{self.thread}")
        for bad in (None, False, {}, {"id": self.bound["id"]}, {"id": "", "thread_id": self.thread}):
            self.identities[self.agent]["bound_task"] = bad
            self.expect_fault(403, self.claim)

    def test_ingress_is_recorded_by_server_once_per_committed_worker_message(self):
        path = "/api/threads/" + self.thread
        task = self.store.handle(self.agent, "POST", "/api/claim", {}, ingress="lan-peer")["task"]
        events = f"/api/tasks/{task['id']}/events"
        running = {"key": "start", "lease": task["lease"], "status": "running", "text": "已定位"}
        self.store.handle(self.agent, "POST", events, running, ingress="lan-peer")
        details = {"project": "sample", "conclusion": "0.1.0"}
        result = {"key": "finish", "lease": task["lease"], "status": "succeeded", "text": "完成", "details": details}
        saved = self.store.handle(self.agent, "POST", events, result, ingress="relay-self")
        self.assertEqual(saved, self.store.handle(self.agent, "POST", events, result, ingress="lan-peer"))

        fresh = Store(self.store.db_path, self.identities)
        messages = fresh.handle(self.agent, "GET", path)["messages"]
        self.assertNotIn("ingress", messages[0])  # prior dispatch did not carry an observation
        self.assertEqual([(m["kind"], m["ingress"]) for m in messages[1:]],
                         [("accepted", "lan-peer"), ("running", "lan-peer"), ("succeeded", "relay-self")])
        self.assertEqual(messages[-1]["id"], saved["id"])
        self.assertEqual(messages[-1]["details"], details)
        for forged in (result | {"ingress": "lan-peer"}, result | {"details": details | {"ingress": "lan-peer"}}):
            self.expect_fault(400, fresh.handle, self.agent, "POST", events, forged)
        # A source-local string in the JSON request may never become a trusted classification.
        self.expect_fault(400, fresh.handle, "owner", "POST", path + "/messages",
                          {"target": self.agent, "key": "spoof", "text": "fake", "ingress": "lan-peer"})
        with self.assertRaises(ValueError):
            fresh.handle(self.agent, "POST", "/api/claim", {}, ingress="192.0.2.1")


if __name__ == "__main__":
    unittest.main()
