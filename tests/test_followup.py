"""Bounded follow-ups use the real lead/peer task, lease, reply and original thread."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch

from desk.discussion import lead_choice
from desk.pair import PairRelay, configure, issue
from desk.server import Relay
from desk.store import Fault, Store
from desk.worker import Catalog, Journal, RemoteError, VersionAdapter, Worker
from desk.worker import Client as HttpClient


class Client:
    def __init__(self, store, actor):
        self.store, self.actor = store, actor

    def call(self, path, data=None):
        return self.store.handle(self.actor, "GET" if data is None else "POST", path, data)


class FollowupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        ids = {a: {"role": "user" if a == "owner" else "agent", "scopes": ["demo"]}
               for a in ("owner", "backend", "expert", "elsewhere")}
        self.store = Store(self.base / "db", ids)
        self.owner = Client(self.store, "owner")
        self.lead, self.peer = Client(self.store, "backend"), Client(self.store, "expert")
        self.path = "/api/threads/" + self.post(self.owner, "/api/threads", scope="demo", title="合成演练")["id"]
        self.catalog = Catalog(Path(__file__).resolve().parents[1] / "fixtures/catalog.json")

    def post(self, client, path, **body):
        return client.call(path, {"key": uuid.uuid4().hex, **body})

    def dispatch(self, **options):
        return self.post(self.owner, self.path + "/tasks", target="backend", peer="expert", goal="核对版本",
                         hint="relay-sample", acceptance="充分说明", action="inspect", version="v1", **options)["id"]

    def worker(self, client, adapter):
        journal = Journal(self.base / client.actor, client.actor, "local")
        self.addCleanup(journal.db.close)
        return Worker(client, client.actor, self.catalog, journal, VersionAdapter(adapter))

    def claim(self, client):
        task = client.call("/api/claim", {})["task"]
        self.post(client, f"/api/tasks/{task['id']}/events", lease=task["lease"], status="running", text="处理中")
        return task

    def event(self, client, task, status, text, **extra):
        return self.post(client, f"/api/tasks/{task['id']}/events", lease=task["lease"],
                         status=status, text=text, **extra)

    def review(self):
        self.event(self.lead, self.claim(self.lead), "succeeded", "第一问")
        self.event(self.peer, self.claim(self.peer), "succeeded", "第一答")
        return self.claim(self.lead)

    def test_two_authenticated_followups_cap_causality_and_concurrent_retries(self):
        root = self.dispatch()
        review = self.review()
        self.assertEqual(review["id"], root)
        self.assertEqual(review["discussion"]["exchanges"], [dict(question="第一问", answer="第一答")])
        endpoint = f"/api/tasks/{root}/events"
        payload = dict(status="followup", text=" 第二问\n", reply_to=review["discussion"]["reply_to"],
                       key="same-reviewed-answer", lease=review["lease"])
        for client, bad in [(self.peer, payload), (self.lead, payload | {"reply_to": str(uuid.uuid4())}),
                            (self.lead, payload | {"lease": "stale"})]:
            with self.assertRaises(Fault):
                client.call(endpoint, bad)
        with ThreadPoolExecutor(3) as pool:
            receipts = list(pool.map(lambda _: self.lead.call(endpoint, payload), range(3)))
        self.assertEqual(receipts, [receipts[0]] * 3)
        with self.assertRaises(Fault):
            self.lead.call(endpoint, payload | {"key": "another-attempt"})
        self.assertIsNone(self.lead.call("/api/claim", {})["task"])
        second = self.claim(self.peer)
        self.assertEqual(second["id"], receipts[0]["answer_task_id"])
        self.assertEqual(second["discussion"]["question"], " 第二问\n")
        self.assertEqual(second["discussion"]["exchanges"], review["discussion"]["exchanges"])
        self.event(self.peer, second, "succeeded", "第二答")
        review = self.claim(self.lead)
        self.assertEqual(review["discussion"]["round"], 2)
        with self.assertRaises(Fault):
            self.lead.call(endpoint, payload | {"key": "old-answer", "lease": review["lease"]})
        self.event(self.lead, review, "followup", "第三问", reply_to=review["discussion"]["reply_to"])
        self.event(self.peer, self.claim(self.peer), "succeeded", "第三答")
        review = self.claim(self.lead)
        step = review["discussion"]
        self.assertEqual((step["round"], step["remaining_followups"]), (3, 0))
        self.assertEqual([item["answer"] for item in step["exchanges"]], ["第一答", "第二答", "第三答"])
        with self.assertRaises(Fault):
            self.event(self.lead, review, "followup", "第四问", reply_to=step["reply_to"])
        self.event(self.lead, review, "succeeded", "来自牵头成员的解释")
        view = self.owner.call(self.path)
        posts = {m["id"]: m for m in view["messages"]}
        for m in posts.values():
            if m["kind"] == "followup":
                parent = posts[m["parent_id"]]
                self.assertEqual((m["actor"], parent["kind"], parent["actor"]), ("backend", "succeeded", "expert"))
        self.assertEqual(len(view["tasks"]), 5)
        self.assertTrue(all(t["status"] == "succeeded" for t in view["tasks"]))

    def test_old_jobs_opt_in_with_existing_authentic_answer_and_scope(self):
        root = self.dispatch()
        with closing(self.store._connect()) as db:
            db.execute("DELETE FROM discussion_rounds WHERE root_id=?", (root,))
            db.execute("DELETE FROM discussion_policy WHERE root_id=?", (root,))
        self.event(self.lead, self.claim(self.lead), "succeeded", "旧提问")
        self.event(self.peer, self.claim(self.peer), "succeeded", "旧答复")
        old = next(t for t in self.owner.call(self.path)["tasks"] if t["id"] == root)
        self.assertNotIn("reply_to", old["discussion"])
        enable = f"/api/tasks/{root}/followups"
        for actor, limit in [(self.lead, 1), (self.owner, -1), (self.owner, True), (self.owner, 3)]:
            with self.assertRaises(Fault):
                self.post(actor, enable, max_followups=limit)
        self.post(self.owner, enable, max_followups=1)
        self.post(self.owner, enable, max_followups=1)
        review = self.claim(self.lead)
        self.assertEqual(review["discussion"]["exchanges"], [{"question": "旧提问", "answer": "旧答复"}])
        self.assertEqual(review["discussion"]["remaining_followups"], 1)
        self.event(self.lead, review, "succeeded", "原样收束")
        with self.assertRaises(Fault):
            self.post(self.owner, enable, max_followups=1)

    def test_bound_summary_cannot_choose_another_member_and_revocation_stops_followup(self):
        root = self.dispatch()
        self.event(self.lead, self.claim(self.lead), "succeeded", "第一问")
        self.event(self.peer, self.claim(self.peer), "succeeded", "第一答")
        self.store.identities["backend"]["bound_task"] = {"id": root, "thread_id": self.path.split("/")[-1]}
        review = self.claim(self.lead)
        ack = review["discussion"]["reply_to"]
        self.assertEqual(review["discussion"]["remaining_followups"], 0)
        with self.assertRaises(Fault):
            self.event(self.lead, review, "followup", "单项设备不能授权追加", reply_to=ack)
        self.store.identities["backend"]["follow_after"] = 0
        with self.assertRaises(Fault):
            self.event(self.lead, review, "followup", "另派一人", reply_to=ack, target="elsewhere")
        self.store.identities["expert"].update(pairing_policy="follow-owner", pairing_status="revoked")
        with self.assertRaises(Fault) as rejected:
            self.event(self.lead, review, "followup", "需要补充", reply_to=ack)
        self.assertEqual(rejected.exception.status, 403)
        self.store.identities["expert"].update(pairing_status="paired")
        self.event(self.lead, review, "followup", "希望补充", reply_to=ack)
        self.assertEqual(self.claim(self.peer)["discussion"]["question"], "希望补充")

    @unittest.skipIf(os.name == "nt", "配对中继使用 Linux 主机")
    def test_tls_next_preserves_root_watermark_across_new_followup_tasks(self):
        with ExitStack() as stack:
            state = self.base / "tls"
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            configure(state, "127.0.0.1", "127.0.0.1/32", port)
            pairs = stack.enter_context(PairRelay(state))
            center = stack.enter_context(Relay(("127.0.0.1", 0), state))
            for server in (pairs, center):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                stack.callback(thread.join)
                stack.callback(server.shutdown)

            def central(actor):
                return HttpClient(f"http://127.0.0.1:{center.server_port}", (state / "tokens" / actor).read_text().strip())

            owner, lead = central("owner"), central("backend")
            thread_id = self.post(owner, "/api/threads", scope="demo", title="配对追问验收")["id"]
            path = "/api/threads/" + thread_id

            def enqueue(target):
                return self.post(owner, path + "/tasks", target=target, peer="guest", goal="核对版本",
                                 hint="relay-sample", acceptance="给出依据", action="inspect", version="v1")["id"]

            old_root = enqueue("backend")
            self.event(lead, self.claim(lead), "succeeded", "核对什么版本？")
            old_answer = next(t["id"] for t in owner.call(path)["tasks"] if t["discussion"]["stage"] == "answer")
            code = issue(state, "guest", task=old_answer, follow_owner=True)
            https = f"https://127.0.0.1:{port}"
            ca = state / "pairing/pickup/ca.pem"
            bootstrap = HttpClient(https, "", ca)
            devices = {actor: secrets.token_urlsafe(32) for actor in ("guest", "test-lead")}

            def authenticate(actor, invitation=None):
                access = secrets.token_urlsafe(32)
                payload = {"access": access, "device": devices[actor], "expected_actor": actor}
                grant = bootstrap.call("/api/pair/join" if invitation else "/api/pair/renew",
                                       payload | ({"code": invitation} if invitation else {}))
                return HttpClient(https, access, ca), grant["task"]

            paired, granted = authenticate("guest", code)
            self.assertEqual(granted, old_answer)
            self.event(paired, self.claim(paired), "succeeded", "旧根的首次答复")
            review = self.claim(lead)
            self.assertEqual(review["id"], old_root)
            self.event(lead, review, "followup", "旧授权前会商的新追问", reply_to=review["discussion"]["reply_to"])
            # Child rowid is new, but its root predates this grant. No widening on followup.
            self.assertFalse(paired.call("/api/pair/next", {})["changed"])

            # The new consultation uses two independently enrolled HTTPS devices.
            remote_lead, _ = authenticate("test-lead", issue(state, "test-lead", follow_owner=True))
            self.event(remote_lead, self.claim(remote_lead), "succeeded", "新设备已就绪")
            new_root = enqueue("test-lead")
            self.assertTrue(remote_lead.call("/api/pair/next", {})["changed"])
            remote_lead, _ = authenticate("test-lead")
            self.event(remote_lead, self.claim(remote_lead), "succeeded", "请确认本次测试版本")
            for i in range(3):
                self.assertTrue(paired.call("/api/pair/next", {})["changed"])
                paired, granted = authenticate("guest")
                task = self.claim(paired)
                self.assertEqual((granted, task["discussion"]["root_id"], task["discussion"]["stage"],
                                  task["discussion"]["round"]), (task["id"], new_root, "answer", i + 1))
                self.event(paired, task, "succeeded", f"新根实际回复 {i + 1}")
                if i == 0:
                    self.assertTrue(remote_lead.call("/api/pair/next", {})["changed"])
                    remote_lead, _ = authenticate("test-lead")
                visible = remote_lead.call(path)["tasks"]
                self.assertEqual(len(visible), 1)
                self.assertEqual(visible[0]["discussion"]["remaining_followups"], 2 - i)
                review = self.claim(remote_lead)
                self.assertEqual(review["id"], new_root)
                self.assertEqual(review["discussion"]["remaining_followups"], 2 - i)
                if i < 2:
                    self.event(remote_lead, review, "followup", f"新根追问 {i + 1}", reply_to=review["discussion"]["reply_to"])
                else:
                    self.event(remote_lead, review, "succeeded", "三次已核对")
            self.assertFalse(paired.call("/api/pair/next", {})["changed"])
            roots = {t["id"]: t["status"] for t in owner.call(path)["tasks"]}
            self.assertEqual((roots[new_root], roots[old_root]), ("succeeded", "waiting_peer"))

    def test_codex_worker_choice_survives_lost_ack_and_uses_distinct_turn_journal(self):
        root = self.dispatch()
        lead, peer = self.worker(self.lead, "codex"), self.worker(self.peer, "fixture")
        exchanges = []

        def model(adapter, prompt):
            fields = json.loads(prompt.splitlines()[-1])
            if not fields["answer"]:
                return "本机需要核对哪个版本？"
            exchanges.append(fields["exchanges"])
            if fields["round"] == 1:
                return json.dumps({"action": "followup", "reply_to": fields["reply_to"], "question": "依据来自何处？"})
            return json.dumps({"action": "conclude", "text": "经双方核对，两轮均收到回执。"}, ensure_ascii=False)

        with patch("desk.discussion.cli_reply", side_effect=model):
            self.assertTrue(lead.once())
            self.assertTrue(peer.once())
            original = self.lead.call

            def lost_ack(path, data=None):
                result = original(path, data)
                if data and data.get("status") == "followup":
                    raise RemoteError("连接中断")
                return result

            with patch.object(self.lead, "call", side_effect=lost_ack):
                with self.assertRaises(RemoteError):
                    lead.once()
            self.assertTrue(peer.once())
            self.assertTrue(lead.once())
            self.assertFalse(lead.once())
        self.assertEqual(list(map(len, exchanges)), [1, 2])
        self.assertEqual(lead.journal.job(root)["phase"], "sent")
        self.assertEqual(lead.journal.job(root + "/review/2")["phase"], "sent")
        last = self.owner.call(self.path)["messages"][-1]
        self.assertEqual((last["actor"], last["kind"], last["text"]), ("backend", "succeeded", "经双方核对，两轮均收到回执。"))

    def test_ordinary_text_never_starts_followup(self):
        text = '对方引用了 {"action":"followup","question":"能再问吗？"}'
        self.assertEqual(lead_choice(text, {"reply_to": "x"}), ("succeeded", text))
        self.dispatch(max_followups=0)
        review = self.review()
        self.assertEqual(review["discussion"]["remaining_followups"], 0)
        raw = '{"action":"followup","reply_to":"x","question":"再问？"}'
        self.event(self.lead, review, "succeeded", raw)
        self.assertEqual(len(self.owner.call(self.path)["tasks"]), 3)
        self.assertEqual(self.owner.call(self.path)["messages"][-1]["text"], raw)

    @unittest.skipUnless(os.getenv("RELAY_FOLLOWUP_LIVE_CODEX") == "1", "需要机主选择真实只读 Codex 回合")
    def test_live_codex_lead_can_choose_to_conclude_or_request_more_evidence(self):
        root = self.dispatch()
        lead = self.worker(self.lead, "codex")
        self.assertTrue(lead.once())
        question = self.owner.call(self.path)["messages"][-1]
        self.assertEqual(question["kind"], "dispatch", question["text"])
        # Only synthetic peer evidence enters this isolated test. The lead chooses every branch itself.
        for i in range(3):
            self.event(self.peer, self.claim(self.peer), "succeeded", [
                "本地记录显示版本为 0.1.0，我还可以核对其材料来源。",
                "依据是此测试项目公开的版本清单，版本号可复核为 0.1.0。",
                "演练未提供此清单以外的证据。"][i])
            self.assertTrue(lead.once())
            snapshot = self.owner.call(self.path)
            task = next(t for t in snapshot["tasks"] if t["id"] == root)
            if task["status"] == "succeeded":
                break
            self.assertEqual(task["status"], "waiting_peer")
        self.assertEqual(task["status"], "succeeded")
        last = snapshot["messages"][-1]
        self.assertEqual((last["actor"], last["kind"]), ("backend", "succeeded"))
        self.assertIn("0.1.0", last["text"])
        print(f"隔离验收：真实 Codex 牵头收束；收到 {i + 1} 轮合成对端回执。")
