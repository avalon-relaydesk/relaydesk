import concurrent.futures
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid

from desk.store import Fault, Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "relay.sqlite3"
        self.people = {
            "owner": {"role": "user", "is_owner": True, "scopes": ["sample", "other"]},
            "reader": {"role": "user", "scopes": ["sample"]},
            "backend": {"role": "agent", "scopes": ["sample"]},
            "expert": {"role": "agent", "scopes": ["sample"], "can_initiate": True},
            "stranger": {"role": "agent", "scopes": ["other"]},
        }
        self.db = Store(self.path, self.people, lease_seconds=30)
        self.thread = self.post("owner", "/api/threads", title="测试帖", scope="sample")["id"]
        self.url = "/api/threads/" + self.thread

    def post(self, actor, path, **fields):
        fields.setdefault("key", str(uuid.uuid4()))
        return self.db.handle(actor, "POST", path, fields)

    def dispatch(self, sender="owner", **fields):
        data = dict(goal="读取版本", hint="示例", context="本地测试", acceptance="回报版本与提交",
                    action="inspect", version="v1", target="backend")
        return self.post(sender, self.url + "/tasks", **(data | fields))

    def claim(self, actor="backend"):
        return self.db.handle(actor, "POST", "/api/claim")["task"]

    def event(self, task, status, text="测试事件", actor=None, **fields):
        payload = dict(lease=task["lease"], status=status, text=text) | fields
        return self.post(actor or task["target"], f"/api/tasks/{task['id']}/events", **payload)

    def read(self, actor="owner"):
        return self.db.handle(actor, "GET", self.url)

    def expect(self, code, func, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.status, code, str(caught.exception))

    def expire(self, task):
        # Advance persisted lease expiry while keeping all other protocol state intact.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE tasks SET lease_end=0 WHERE id=?", (task["id"],))

    def test_owner_quotes_one_public_message_to_the_recipient(self):
        original = self.post("owner", self.url + "/messages", text="先核对范围。")["id"]
        params = dict(parent_id=original, goal="根据这句你如何分工？", quote_parent=True, mode="question")
        job = self.dispatch(**params, key="quote")
        self.assertEqual(job, self.dispatch(**params, key="quote"))
        assigned = self.claim()
        self.assertEqual(assigned["parent_id"], original)
        self.assertIn("先核对范围。", assigned["context"])
        self.event(assigned, "clarification", "需要私下明确的目录")
        private = self.read()["messages"][-1]["id"]
        self.expect(400, self.dispatch, **(params | {"parent_id": private}))
        self.expect(400, self.dispatch, **(params | {"parent_id": str(uuid.uuid4())}))
        self.expect(400, self.dispatch, "expert", **params)

    def test_thread_persistence_chat_is_passive_and_dispatch_is_atomic(self):
        self.post("owner", self.url + "/messages", text="@backend 查版本", target="backend")
        self.post("expert", self.url + "/messages", text="@backend 已收到")
        self.assertEqual(self.read()["tasks"], [])
        self.assertIsNone(self.claim())
        item = self.dispatch(key="client-send")
        self.assertEqual(self.dispatch(key="client-send"), item)
        self.expect(409, self.dispatch, key="client-send", goal="另一任务")
        self.db = Store(self.path, self.people)
        claimed = self.claim()
        self.assertEqual(claimed["id"], item["id"])
        self.assertEqual(claimed["previous_status"], "queued")
        self.assertIsNone(self.claim())
        self.event(claimed, "running")
        delivery = self.event(claimed, "succeeded", key="upload", details={"commit": "a" * 40})
        replay = self.event(claimed, "succeeded", key="upload", lease="old-lease",
                            details={"commit": "a" * 40})
        self.assertEqual(delivery, replay)
        self.expect(409, self.event, claimed, "succeeded", key="upload", details={"commit": "b" * 40})
        thread = self.read()
        self.assertEqual([m["kind"] for m in thread["messages"]],
                         ["chat", "chat", "dispatch", "accepted", "running", "succeeded"])
        self.assertEqual(thread["messages"][-1]["parent_id"], thread["messages"][-2]["id"])
        t = thread["tasks"][0]
        self.assertLessEqual(t["enqueued_at"], t["claimed_at"])
        self.assertLessEqual(t["claimed_at"], t["started_at"])
        self.assertLessEqual(t["started_at"], t["finished_at"])
        self.assertNotIn("lease", t)
        self.assertIsNone(self.claim())

    def test_simultaneous_claim_and_idempotent_submission(self):
        def send(_):
            return self.dispatch(key="same-click")["id"]
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            self.assertEqual(len(set(pool.map(send, range(12)))), 1)
            claimed = list(pool.map(lambda _: self.claim(), range(12)))
        self.assertEqual(len([x for x in claimed if x]), 1)
        self.assertEqual(len(self.read()["messages"]), 2)

    def test_exact_claim_leaves_other_tasks_queued_and_respects_lease(self):
        first = self.dispatch()
        second = self.dispatch()
        route = "/api/tasks/" + second["id"] + "/claim"
        self.expect(403, self.post, "expert", route)
        self.expect(403, self.post, "stranger", route)
        chosen = self.db.handle("backend", "POST", route)["task"]
        self.assertEqual(chosen["id"], second["id"])
        self.assertIsNone(self.db.handle("backend", "POST", route)["task"])
        self.assertEqual(self.claim()["id"], first["id"])
        self.expire(chosen)
        self.assertNotEqual(self.db.handle("backend", "POST", route)["task"]["lease"], chosen["lease"])
        protected = self.dispatch(action="release")
        self.assertIsNone(self.post("backend", "/api/tasks/" + protected["id"] + "/claim")["task"])

    def test_fencing_and_uncertainty_survive_two_reclaims(self):
        self.dispatch()
        old = self.claim()
        renew = self.post("backend", f"/api/tasks/{old['id']}/renew", lease=old["lease"])
        self.assertGreaterEqual(renew["expires_at"], old["expires_at"])
        self.event(old, "running", key="prior-start")
        self.expire(old)
        self.expect(409, self.event, old, "succeeded")
        recovered = self.claim()
        self.assertEqual(recovered["previous_status"], "running")
        self.assertNotEqual(recovered["lease"], old["lease"])
        self.expect(409, self.event, old, "failed")
        self.expire(recovered)
        second = self.claim()
        self.assertEqual(second["previous_status"], "running")
        self.event(second, "decision", text="结果待核，是否结束？",
                   details={"action": "product", "version": "check-1"})
        self.assertIsNone(self.claim())
        self.assertEqual(self.read()["tasks"][0]["status"], "decision")

    def test_clarification_visible_and_answerable_only_to_participants(self):
        self.dispatch(sender="expert")
        task = self.claim()
        self.event(task, "clarification", text="请选择 A 或 B", details={"options": ["A", "B"]})
        self.assertIsNone(self.claim())
        self.assertEqual(self.read("expert")["messages"][-1]["target"], "expert")
        self.assertEqual(self.read("backend")["messages"][-1]["kind"], "clarification")
        self.assertNotIn("clarification", [m["kind"] for m in self.read("owner")["messages"]])
        clarify = f"/api/tasks/{task['id']}/clarify"
        self.expect(403, self.post, "owner", clarify, hint="B")
        self.post("expert", clarify, hint="B")
        self.assertNotIn("hint", self.read("owner")["tasks"][0])
        self.assertEqual(self.claim()["hint"], "B")

    def test_bound_human_approval_and_decline(self):
        item = self.dispatch(action="release", version="release-1")
        self.assertIsNone(self.claim())
        path = f"/api/tasks/{item['id']}/decision"
        for actor in ("backend", "expert", "reader"):
            self.expect(403, self.post, actor, path, action="release", version="release-1", approve=True)
        for action, version in (("permission", "release-1"), ("release", "release-2")):
            self.expect(409, self.post, "owner", path, action=action, version=version, approve=True)
        self.expect(400, self.post, "owner", path, action="release", version="release-1", approve="yes")
        self.post("owner", path, action="release", version="release-1", approve=True)
        task = self.claim()
        self.assertTrue(task["approved"])
        self.event(task, "decision", details={"action": "permission", "version": "review-2"})
        self.assertIsNone(self.claim())
        self.expect(409, self.post, "owner", path, action="release", version="release-1", approve=True)
        self.post("owner", path, action="permission", version="review-2", approve=False)
        self.assertEqual(self.read()["tasks"][0]["status"], "failed")
        self.assertIsNone(self.claim())

    def test_sensitive_clarification_invalidates_old_approval(self):
        item = self.dispatch(action="permission", version="v1")
        decision = f"/api/tasks/{item['id']}/decision"
        self.post("owner", decision, action="permission", version="v1", approve=True)
        task = self.claim()
        self.event(task, "clarification", text="请确认项目")
        self.post("owner", f"/api/tasks/{item['id']}/clarify", hint="另一个已授权项目")
        self.assertIsNone(self.claim())
        self.expect(409, self.post, "owner", decision, action="permission", version="v1", approve=True)
        updated = self.read()["tasks"][0]
        self.assertNotEqual(updated["version"], "v1")
        self.post("owner", decision, action="permission", version=updated["version"], approve=True)
        self.assertEqual(self.claim()["hint"], "另一个已授权项目")

    def test_scope_checks_forgery_replay_and_invalid_inputs(self):
        self.expect(401, self.read, "anonymous")
        self.expect(403, self.read, "stranger")
        self.assertEqual(self.db.handle("stranger", "GET", "/api/threads")["threads"], [])
        self.expect(403, self.dispatch, target="stranger")
        self.expect(403, self.post, "owner", self.url + "/messages", text="Hi", target="stranger")
        self.expect(400, self.db.handle, "owner", "POST", self.url + "/messages",
                    {"actor": "expert", "text": "Hi", "key": "spoof"})
        self.expect(403, self.dispatch, target="reader")
        self.expect(400, self.dispatch, action="run-command")
        self.expect(403, self.post, "backend", "/api/threads", title="绕过递归上限", scope="sample")
        self.assertEqual(self.read()["tasks"], [])
        self.dispatch(key="before-revocation")
        self.people["owner"]["scopes"] = ["other"]
        self.expect(403, self.dispatch, key="before-revocation")
        self.people["backend"]["scopes"] = ["other"]
        self.assertIsNone(self.claim())

    def test_causality_agent_initiation_and_caps(self):
        self.db = Store(self.path, self.people, max_depth=2, max_tasks=3)
        self.expect(403, self.dispatch, sender="backend")
        root = self.dispatch(sender="expert", target="backend")
        self.expect(403, self.dispatch, sender="expert")
        self.expect(409, self.dispatch, sender="backend", parent_id=root["message_id"], lease="not-claimed")
        backend = self.claim()
        plain = self.post("backend", self.url + "/messages", parent_id=root["message_id"],
                          target="expert", text="@Expert 请看本帖讨论")
        self.assertEqual(len(self.read()["tasks"]), 1)
        child = self.dispatch(sender="backend", target="expert", parent_id=plain["id"], lease=backend["lease"])
        expert = self.claim("expert")
        self.expect(409, self.dispatch, sender="expert", parent_id=child["message_id"], lease=expert["lease"])
        self.expect(403, self.dispatch, sender="backend", parent_id=child["message_id"])
        self.expect(403, self.dispatch, sender="expert", parent_id=root["message_id"])
        self.expect(400, self.dispatch, parent_id="nonexistent")
        self.dispatch()
        self.expect(409, self.dispatch)
        self.assertEqual(len(self.read()["tasks"]), 3)

    def test_child_dispatch_fenced_across_parent_reclaim(self):
        parent = self.dispatch()
        held = self.claim()
        params = dict(sender="backend", target="expert", parent_id=parent["message_id"])
        self.expect(400, self.dispatch, **params)
        child = self.dispatch(**params, lease=held["lease"], key="committed-child")
        self.expire(held)
        self.expect(409, self.dispatch, **params, lease=held["lease"], key="second-child")
        current = self.claim()
        self.assertEqual(current["id"], held["id"])
        self.expect(409, self.dispatch, **params, lease=held["lease"], key="second-child")
        self.assertEqual(child, self.dispatch(**params, lease=held["lease"], key="committed-child"))
        self.assertEqual(child, self.dispatch(**params, lease=current["lease"], key="committed-child"))
        self.dispatch(**params, lease=current["lease"], key="second-child")
        self.assertEqual(len(self.read()["tasks"]), 3)

    def test_transitions_and_bad_events_rollback(self):
        self.dispatch()
        task = self.claim()
        self.expect(409, self.event, task, "succeeded")
        self.expect(409, self.event, task, "queued")
        self.expect(403, self.event, task, "running", actor="expert")
        self.expect(400, self.event, task, "decision", details={"action": "unrecognized"})
        self.assertEqual(self.read()["tasks"][0]["status"], "accepted")
        self.event(task, "failed", text="测试文件不存在")
        self.expect(409, self.event, task, "running")


if __name__ == "__main__":
    unittest.main()
