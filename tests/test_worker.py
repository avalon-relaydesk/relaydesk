from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from desk.service import release_worker
from desk.store import Fault, Store
from desk.worker import Catalog, Client, Journal, RemoteError, VersionAdapter, Worker


class LocalRelay:
    """Exercise the same store transactions as HTTP while controlling ack loss."""
    def __init__(self, store):
        self.store = store
        self.fail_before = self.fail_after = None
        self.renewals = 0

    def call(self, route, data=None):
        state = (data or {}).get("status")
        if state and state == self.fail_before:
            self.fail_before = None
            raise RemoteError("lost before delivery")
        result = self.store.handle("backend", "GET" if data is None else "POST", route, data)
        if route.endswith("/renew"):
            self.renewals += 1
        if state and state == self.fail_after:
            self.fail_after = None
            raise RemoteError("lost after commit")
        return result


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "central.sqlite", {
            "owner": {"scopes": ["demo"], "role": "user"},
            "backend": {"scopes": ["demo"], "role": "agent"},
            "other": {"scopes": ["demo"], "role": "agent"},
        }, lease_seconds=1)
        self.client = LocalRelay(self.store)
        self.catalog = Catalog(Path(__file__).resolve().parents[1] / "fixtures/catalog.json")
        self.journal = self.make_journal()
        self.worker = Worker(self.client, "backend", self.catalog, self.journal)
        self.thread = self.create_thread()

    def make_journal(self, name="worker.db"):
        journal = Journal(self.root / name, "backend", "local-test")
        self.addCleanup(journal.db.close)
        return journal

    def create_thread(self):
        return self.post("/api/threads", title="验收帖", scope="demo")["id"]

    def post(self, route, actor="owner", **data):
        return self.store.handle(actor, "POST", route, dict(data, key=uuid.uuid4().hex))

    def dispatch(self, **changes):
        payload = dict(target="backend", goal="读取测试项目版本", hint="relay-sample",
                       context="只读版本核验", acceptance="返回版本及校验摘要", action="inspect", version="v1")
        return self.post(f"/api/threads/{self.thread}/tasks", **(payload | changes))["id"]

    def read(self, actor="owner"):
        return self.store.handle(actor, "GET", f"/api/threads/{self.thread}")

    def expire(self, tid):
        # Model a lease expiry without a wall-clock wait.
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            db.execute("UPDATE tasks SET lease_end=0 WHERE id=?", (tid,))

    def test_new_then_resume_local_history_and_artifact(self):
        first = self.dispatch()
        self.worker.once()
        restarted = Worker(self.client, "backend", self.catalog, self.make_journal())
        second = self.dispatch()
        restarted.once()
        deliveries = [m for m in self.read()["messages"] if m["kind"] == "succeeded"]
        a, b = [m["details"] for m in deliveries]
        self.assertEqual([m["task_id"] for m in deliveries], [first, second])
        self.assertEqual((a["session_mode"], b["session_mode"]), ("new", "resume"))
        self.assertEqual(a["session"], b["session"])
        self.assertIn("此前有 1 次", b["verification"])
        self.assertTrue(a["session"].startswith("test-"))
        self.assertEqual(json.loads(b["artifact_body"])["version"], "0.1.0")
        self.assertEqual(b["artifact"], "sha256:" + hashlib.sha256(b["artifact_body"].encode()).hexdigest())
        self.assertNotIn(str(self.catalog.projects[0].path), json.dumps(self.read(), ensure_ascii=False))

    def test_scope_exact_ambiguity_and_private_clarification(self):
        cat = self.root / "catalog.json"
        path = str(self.catalog.projects[0].path)
        cat.write_text(json.dumps({"projects": [
            {"scope": "demo", "alias": "同名", "path": path, "hints": ["蓝"]},
            {"scope": "demo", "alias": "同名", "path": "missing", "hints": ["红"]},
            {"scope": "elsewhere", "alias": "其他范围", "path": path, "hints": ["蓝"]},
        ]}))
        self.worker.catalog = Catalog(cat)
        tid = self.dispatch(hint="同名")
        self.worker.once()
        detail = self.read()
        self.assertEqual(detail["tasks"][0]["status"], "clarification")
        notice = detail["messages"][-1]
        self.assertEqual(notice["target"], "owner")
        self.assertIn("蓝", notice["text"])
        self.assertNotIn("其他范围", notice["text"])
        self.assertNotIn("clarification", [m["kind"] for m in self.read("other")["messages"]])
        self.post(f"/api/tasks/{tid}/clarify", hint="蓝")
        self.worker.once()
        self.assertEqual(self.read()["tasks"][0]["status"], "succeeded")
        self.assertIsNone(self.worker.catalog.resolve("demo", path)[0])

    def test_missing_fixture_session_falls_back_to_new(self):
        project = self.catalog.projects[0]
        file = self.root / "catalog.json"
        file.write_text(json.dumps({"projects": [{"scope": "demo", "alias": "relay-sample",
            "path": str(project.path), "session": "test-absent"}]}))
        self.worker.catalog = Catalog(file)
        self.dispatch()
        self.worker.once()
        self.assertEqual(self.read()["messages"][-1]["details"]["session_mode"], "new")

    def test_result_lost_before_delivery_replays_without_execution(self):
        tid = self.dispatch()
        self.client.fail_before = "succeeded"
        with self.assertRaises(RemoteError):
            self.worker.once()
        self.assertEqual(self.read()["tasks"][0]["status"], "running")
        self.expire(tid)
        restarted = Worker(self.client, "backend", self.catalog, self.make_journal())
        with patch.object(restarted.adapter, "inspect", side_effect=AssertionError("ran twice")):
            restarted.once()
        self.assertEqual(self.read()["tasks"][0]["status"], "succeeded")
        self.assertEqual(self.journal.db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)

    def test_ack_lost_after_commit_settles_without_new_claim(self):
        tid = self.dispatch()
        self.client.fail_after = "succeeded"
        with self.assertRaises(RemoteError):
            self.worker.once()
        self.assertEqual(self.journal.job(tid)["phase"], "ready")
        with patch.object(self.worker.adapter, "inspect", side_effect=AssertionError("ran twice")):
            self.assertFalse(self.worker.once())
        self.assertEqual(self.journal.job(tid)["phase"], "sent")
        self.assertEqual([m["kind"] for m in self.read()["messages"]].count("succeeded"), 1)

    def test_indeterminate_local_execution_pauses_for_bound_decision(self):
        tid = self.dispatch()
        with patch.object(self.worker.adapter, "inspect", side_effect=ArithmeticError("simulated crash")):
            with self.assertRaises(ArithmeticError):
                self.worker.once()
        self.expire(tid)
        with patch.object(self.worker.adapter, "inspect", side_effect=AssertionError("re-executed")):
            self.worker.once()
            waiting = self.read()["tasks"][0]
            self.assertEqual((waiting["status"], waiting["action"], waiting["version"]), ("decision", "product", "v1"))
            self.assertFalse(self.worker.once())
            self.post(f"/api/tasks/{tid}/decision", action="product", version="v1", approve=True)
            self.worker.once()
            self.assertEqual(self.read()["tasks"][0]["status"], "failed")

    def test_lost_journal_checks_relay_before_executing(self):
        tid = self.dispatch()
        self.client.fail_before = "succeeded"
        with self.assertRaises(RemoteError):
            self.worker.once()
        self.expire(tid)
        fresh = Worker(self.client, "backend", self.catalog, self.make_journal("new.db"))
        with patch.object(fresh.adapter, "inspect", side_effect=AssertionError("ran without a journal")):
            with self.assertRaises(Fault) as caught:
                fresh.once()
            self.assertEqual(caught.exception.status, 403)
            # Local admin release after the old lease expires is an explicit migration.
            self.assertTrue(release_worker(self.root, "backend"))
            fresh.once()
        self.assertEqual(self.read()["tasks"][0]["status"], "decision")

    def test_fixture_cannot_execute_other_goals_or_protected_actions(self):
        unsupported = self.dispatch(goal="读取测试项目版本并发布")
        mismatch = self.dispatch(acceptance="返回项目依赖和所有测试覆盖率")
        changed_scope = self.dispatch(context="请改查另一个目录")
        approved = self.dispatch(action="release")
        self.post(f"/api/tasks/{approved}/decision", action="release", version="v1", approve=True)
        with patch.object(self.worker.adapter, "inspect", side_effect=AssertionError("executed")):
            for _ in range(4):
                self.worker.once()
        self.assertEqual({t["id"]: t["status"] for t in self.read()["tasks"]},
                         {i: "failed" for i in (unsupported, mismatch, changed_scope, approved)})

    def test_heartbeat_renews_during_long_read(self):
        self.store.lease_seconds = 0.6
        self.dispatch()
        inspect = self.worker.adapter.inspect

        def slower(*args):
            time.sleep(0.85)
            return inspect(*args)

        with patch.object(self.worker.adapter, "inspect", side_effect=slower):
            self.worker.once()
        self.assertGreaterEqual(self.client.renewals, 2)
        self.assertEqual(self.read()["tasks"][0]["status"], "succeeded")

    def test_adapter_isolation_and_private_codex_ids(self):
        self.dispatch()
        self.worker.once()
        worker = Worker(self.client, "backend", self.catalog, self.journal, VersionAdapter("codex"))
        provider_id = str(uuid.uuid4())
        replacement = str(uuid.uuid4())
        with (
            patch("desk.codex_reader.session_belongs_to", side_effect=[True, False]) as check,
            patch("desk.codex_reader.read_version", side_effect=[
                (provider_id, "new"), (provider_id, "resume"), (replacement, "new")]) as run,
        ):
            for _ in range(3):
                self.dispatch()
                worker.once()
            self.assertEqual([c.args[1] for c in check.call_args_list], [provider_id, provider_id])
            self.assertEqual([c.args[1] for c in run.call_args_list], [None, provider_id, None])
        detail = self.read()
        deliveries = [m["details"] for m in detail["messages"] if m["kind"] == "succeeded"]
        self.assertEqual([m["session_mode"] for m in deliveries], ["new", "new", "resume", "new"])
        self.assertNotEqual(deliveries[0]["session"], deliveries[1]["session"])
        self.assertEqual(deliveries[1]["session"], deliveries[2]["session"])
        self.assertNotEqual(deliveries[2]["session"], deliveries[3]["session"])
        self.assertNotIn(provider_id, json.dumps(detail))
        self.assertNotIn(replacement, json.dumps(detail))

    def test_codex_existing_session_requires_local_project_verification(self):
        configured = str(uuid.uuid4())
        other = str(uuid.uuid4())
        cat = self.root / "known-session.json"
        cat.write_text(json.dumps({"projects": [{"scope": "demo", "alias": "relay-sample",
            "path": str(self.catalog.projects[0].path), "codex_session": configured}]}))
        worker = Worker(self.client, "backend", Catalog(cat), self.journal, VersionAdapter("codex"))
        with patch("desk.codex_reader.session_belongs_to", side_effect=[False, True]) as check:
            with patch("desk.codex_reader.read_version", side_effect=[(other, "new"), (configured, "resume")]) as run:
                for _ in range(2):
                    self.thread = self.create_thread()
                    self.dispatch()
                    worker.once()
            self.assertEqual([c.args[1] for c in check.call_args_list], [configured, configured])
            self.assertEqual([c.args[1] for c in run.call_args_list], [None, configured])
        self.assertEqual(self.read()["messages"][-1]["details"]["session_mode"], "resume")
        self.assertNotIn(configured, json.dumps(self.read()))

    def test_codex_indeterminate_turn_posts_decision_immediately(self):
        from desk.codex_reader import CodexOutcomeUnknown
        worker = Worker(self.client, "backend", self.catalog, self.journal, VersionAdapter("codex"))
        tid = self.dispatch()
        with patch("desk.codex_reader.read_version", side_effect=CodexOutcomeUnknown("timeout")) as turn:
            worker.once()
            self.assertEqual(self.read()["tasks"][0]["status"], "decision")
            self.post(f"/api/tasks/{tid}/decision", action="product", version="v1", approve=True)
            worker.once()
        self.assertEqual(turn.call_count, 1)
        self.assertEqual(self.read()["tasks"][0]["status"], "failed")

    def test_rejects_plaintext_remote_token_and_journal_collision(self):
        with self.assertRaises(ValueError):
            Client("http://remote.example", "token")
        with self.assertRaises(ValueError):
            Client("https://user:password@relay.example", "token")
        with self.assertRaises(ValueError):
            Journal(self.root / "worker.db", "other", "local-test")
        self.dispatch()
        with self.journal.exclusive():
            self.assertFalse(self.worker.once())
        self.assertEqual(self.read()["tasks"][0]["status"], "queued")


if __name__ == "__main__":
    unittest.main()
