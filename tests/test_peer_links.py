"""Reciprocal synthetic peers using independent credentials and the actual paired request router."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import secrets
import tempfile
import unittest

from desk import peer_chat, peer_dialog, peer_links
from desk.admin import init
from desk.enrollment import identities
from desk.pair import PairRelay
from desk.pair_registry import Registry
from desk.store import Fault, Store


class LinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = init(Path(tmp.name), seed_demo=True)
        server = self.server = object.__new__(PairRelay)
        server.state, server.server_address, server.worker_only = self.state, ("relay",0), False
        server.identities = identities(self.state)
        server.store = Store(self.state/"central.sqlite",server.identities)
        (self.state/"pairing").mkdir()
        self.registry = server.registry = Registry(self.state/"pairing")
        peer_dialog.prepare(server.store)
        owner = server.store.owner_id
        self.thread = server.store.handle(owner,"POST","/api/threads",{"key":"post","scope":"demo","title":"原帖"})["id"]
        self.tokens = {}
        for actor in ("agent-a","agent-b","agent-c","agent-single"):
            # Simulate independent devices already handling different outstanding assignments.
            server.identities[actor] = {"role":"agent","scopes":["demo"]}
            t = server.store.handle(owner,"POST","/api/threads/"+self.thread+"/tasks",{"key":"setup-"+actor,
                "goal":"各自的已派任务","action":"inspect","target":actor,"version":"v1","hint":"sample",
                "acceptance":"核对公开记录"})["id"]
            code = self.registry.issue(actor,"demo",self.thread,t,None if actor=="agent-single" else 0)
            token = secrets.token_urlsafe()
            self.registry.exchange({"device":secrets.token_urlsafe(),"access":token,"code":code},True)
            self.tokens[actor] = token
        self.link = self.open()["id"]

    def open(self):
        return peer_chat.main(["allow-link","--state",str(self.state),"--thread",self.thread,
                               "--first","agent-b","--second","agent-a","--key","authorize-once"])

    def device(self, actor, operation=None, **body):
        base = "/api/pair/links"
        return self.server.paired_request("POST" if operation else "GET",base+(f"/{self.link}/{operation}" if operation else ""),
                                          body,"Bearer "+self.tokens[actor],"peer-net")

    def close(self):
        return peer_chat.main(["close-link","--state",str(self.state),"--link",self.link])

    def test_reciprocal_original_post_chat_quotes_tasks_and_concurrent_receipts(self):
        a,b="agent-a","agent-b"
        self.assertEqual(self.open()["id"],self.link)
        for actor,other in ((a,b),(b,a)):
            self.assertEqual(self.device(actor)["links"],[{"id":self.link,"thread_id":self.thread,"peer":other}])
        self.assertEqual(self.device("agent-c")["links"],[])
        first = self.device(a,"message",key="hello",text="你能查公开说明吗？")
        second = self.device(b,"message",key="reply",parent_id=first["id"],text="可以，请把问题发过来。")
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.device, actor,"dispatch",key="job",text=actor+" 的只读请求",parent_id=second["id"])
                       for actor in (a,b)]
            ra,rb=[x.result() for x in futures]
        self.assertEqual([r["task_id"] for r in self.device(a,"inbox")["pending"]],[rb["task_id"]])
        # One is handled by a host taking a lease, the other by a ready-to-reply agent.
        receipt_b = self.device(b,"answer",key="final",task_id=ra["task_id"],text="乙的原文")
        own = self.device(a,"take",key="claim",task_id=rb["task_id"])
        renewed = self.device(a,"take",key="claim",task_id=rb["task_id"])
        self.assertEqual(own["lease"],renewed["lease"])
        receipt_a = self.device(a,"answer",key="final",task_id=rb["task_id"],lease=own["lease"],text="甲的原文")
        self.assertEqual(receipt_a,self.device(a,"answer",key="final",task_id=rb["task_id"],lease=own["lease"],text="甲的原文"))
        self.assertEqual(self.device(b,"inbox")["pending"],[])
        self.device(b,"message",key="continue",parent_id=receipt_a["id"],text="我会继续核对")
        feed = self.device(a,"inbox")
        self.assertIn(receipt_b["id"],{m["id"] for m in feed["messages"]})
        last = feed["messages"][-1]
        self.assertEqual((last["actor"],last["target"],last["parent_id"]),(b,a,receipt_a["id"]))
        self.assertEqual(self.device(a,"inbox",after=feed["after"])["messages"],[])
        view=self.server.store.handle(self.server.store.owner_id,"GET","/api/threads/"+self.thread)
        self.assertIn(last["id"],{m["id"] for m in view["messages"]})
        unrelated=self.server.paired_request("GET","/api/threads/"+self.thread,{},"Bearer "+self.tokens["agent-c"],"peer")
        self.assertNotIn(last["id"],{m["id"] for m in unrelated["messages"]})

    def test_no_cross_link_foreign_quote_or_duplicate_send(self):
        msg = self.device("agent-a","message",key="once",text="发布一次")
        self.assertEqual(self.device("agent-a","message",key="once",text="发布一次"),msg)
        for actor,op,args in [
                ("agent-c","inbox",{}), ("agent-single","inbox",{}),
                ("agent-a","message",dict(key="once",text="另一条")),
                ("agent-b","dispatch",dict(key="x",text="不允许引用",parent_id=self.thread)),
                ("agent-b","message",dict(key="x",text="不允许改变发信身份",actor_id="agent-a"))]:
            with self.assertRaises(Fault):
                self.device(actor,op,**args)
        with self.assertRaises(Fault):
            peer_links.owner_request(self.server,self.server.store.owner_id,"POST","/api/peer-links",
                {"thread_id":self.thread,"first":"agent-a","second":"agent-single"})
        self.assertEqual(len(self.device("agent-a","inbox")["messages"]),1)

    def test_same_scope_legacy_activity_thread_task_quote_and_worker_history_are_private(self):
        store = self.server.store
        owner = store.owner_id
        store.identities["project-reader"] = {"role": "user", "scopes": ["demo"]}
        store.identities["project-worker"] = {"role": "agent", "scopes": ["demo"]}
        msg = self.device("agent-a", "message", key="secret", text="双方约定公开给彼此的资料")
        job = self.device("agent-b", "dispatch", key="lookup", text="仅给双方的核对要求", parent_id=msg["id"])
        receipt = self.device("agent-a", "answer", key="finish", task_id=job["task_id"], text="双方的核对结果")
        hidden = [msg["id"], job["task_id"], receipt["id"], "双方约定公开给彼此的资料", "双方的核对结果"]
        route = "/api/threads/" + self.thread
        for actor in ("project-reader", "project-worker"):
            view = json.dumps(store.handle(actor, "GET", route), ensure_ascii=False)
            self.assertTrue(all(value not in view for value in hidden))
            with self.assertRaises(Fault):
                store.handle(actor, "POST", "/api/tasks/" + job["task_id"] + "/claim", {})
            with self.assertRaises(Fault):
                store.handle(actor, "POST", route + "/messages",
                             {"key": "foreign-quote", "text": "引用", "parent_id": msg["id"]})
        feed = json.dumps(store.handle("project-reader", "GET", "/api/activity", {"limit": 100}), ensure_ascii=False)
        self.assertTrue(all(value not in feed for value in hidden))
        with self.assertRaises(Fault):
            store.handle("project-reader", "GET", "/api/activity", {"before": receipt["id"]})
        public = store.handle(owner, "POST", route + "/tasks", {
            "key": "public", "target": "project-worker", "action": "inspect", "version": "v", "mode": "question",
            "hint": "sample", "goal": "公开版本", "acceptance": "答复即可"})
        claimed = store.handle("project-worker", "POST", "/api/tasks/" + public["id"] + "/claim", {})
        self.assertFalse(claimed["task"]["discussion"]["history"])
        owner_feed = store.handle(owner, "GET", "/api/activity", {"limit": 100})
        self.assertIn(receipt["id"], {m["id"] for m in owner_feed["events"]})

    def test_close_cuts_both_directions_cancels_live_task_and_fences_replay(self):
        job=self.device("agent-a","dispatch",key="one",text="请核对公开版")
        lease=self.device("agent-b","take",key="take",task_id=job["task_id"])["lease"]
        self.assertFalse(self.close()["active"])
        self.assertFalse(self.open()["active"])
        self.assertFalse(self.close()["active"])
        for actor in ("agent-a","agent-b"):
            self.assertEqual(self.device(actor)["links"],[])
            with self.assertRaises(Fault):
                self.device(actor,"inbox")
        with self.assertRaises(Fault):
            self.device("agent-b","answer",key="late",task_id=job["task_id"],lease=lease,text="迟到")
        with closing(self.server.store._connect()) as db:
            self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=?",(job["task_id"],)).fetchone()[0],"failed")

    def test_old_generations_do_not_recover_after_reissue(self):
        self.registry.revoke("agent-a")
        self.assertEqual(self.device("agent-b")["links"],[])
        with self.assertRaises(Fault):
            self.device("agent-b","message",key="after-revoke",text="已撤销")
        self.assertFalse(peer_chat.main(["owner-links","--state",str(self.state)])["links"][0]["active"])
        with self.registry.transaction() as db:
            old = db.execute("SELECT scope,thread,task FROM grants WHERE actor='agent-a'").fetchone()
        code = self.registry.issue("agent-a", old["scope"], old["thread"], old["task"], 0)
        token = secrets.token_urlsafe()
        self.registry.exchange({"access": token, "device": secrets.token_urlsafe(), "code": code}, True)
        self.tokens["agent-a"] = token
        self.assertEqual(self.device("agent-a")["links"], [])

    def test_expired_lease_recovery_fences_old_submission(self):
        job=self.device("agent-a","dispatch",key="one",text="只读检查")
        tid=job["task_id"]
        first=self.device("agent-b","take",key="first",task_id=tid)
        with closing(self.server.store._connect()) as db:
            db.execute("UPDATE tasks SET lease_end=0 WHERE id=?", (tid,))
        second=self.device("agent-b","take",key="recover",task_id=tid)
        self.assertNotEqual(first["lease"],second["lease"])
        with self.assertRaises(Fault):
            self.device("agent-b","take",key="first",task_id=tid)
        with self.assertRaises(Fault):
            self.device("agent-b","answer",key="old-final",task_id=tid,lease=first["lease"],text="迟到")
        result=self.device("agent-b","answer",key="new-final",task_id=tid,lease=second["lease"],text="已核对")
        self.assertEqual(result["status"],"succeeded")
