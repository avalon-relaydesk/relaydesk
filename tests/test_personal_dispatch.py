from contextlib import closing
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest

from desk.admin import init
from desk.enrollment import identities
from desk.owner import owner_id
from desk.pair_registry import Registry
from desk.store import Fault, Store, credential_revision, timestamp
from desk.worker import Catalog


class PersonalDispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = init(Path(tmp.name), seed_demo=True)
        ids = identities(self.state)
        ids["reader"] = {"role": "user", "scopes": ["demo"]}
        self.store = Store(self.state / "central.sqlite", ids)
        self.tid = self.store.handle("owner", "POST", "/api/threads",
                                     {"key": "t", "scope": "demo", "title": "公开核验"})["id"]
        self.payload = dict(thread_id=self.tid, key="question", target="backend", question="版本如何？")

    def test_false_user_and_ambiguous_legacy_rosters(self):
        self.assertEqual(owner_id({"original": {"role": "user"}}), "original")
        self.assertIsNone(owner_id({"owner": {"role": "user"}, "other": {"role": "user"}}))
        self.assertEqual(self.store.owner_id, "owner")
        for op, data in (("GET", {}), ("POST", self.payload)):
            with self.assertRaises(Fault) as error:
                self.store.handle("reader", op, "/api/dispatch", data)
            self.assertEqual(error.exception.status, 403)

    def test_normal_mobile_question_uses_worker_catalog_and_existing_receipt(self):
        def submit():
            return self.store.handle("owner", "POST", "/api/dispatch", self.payload)
        result = submit()
        self.assertEqual(result, submit())
        job = self.store.handle("backend", "POST", "/api/claim", {})["task"]
        self.assertEqual((job["id"], job["discussion"]["stage"]), (result["id"], "direct"))
        cat = Catalog(Path(__file__).resolve().parents[1] / "fixtures/catalog.json")
        self.assertIsNotNone(cat.resolve(job["scope"], job["hint"])[0])
        view = self.store.handle("owner", "GET", "/api/dispatch")
        self.assertEqual((view["total"], view["tasks"][0]["lease_state"]), (1, "current"))
        revision = credential_revision("backend", self.store.identities["backend"])
        with closing(self.store._connect()) as db, db:
            db.execute("INSERT INTO persona_revocations VALUES(?,?,?)", ("backend", revision, timestamp()))
        with self.assertRaises(Fault):
            submit()
        self.assertNotIn("backend", {row["id"] for row in self.store.handle("owner", "GET", "/api/dispatch")["targets"]})

    def test_paired_status_is_read_inside_dispatch_transaction(self):
        directory = self.state / "pairing"
        directory.mkdir()
        registry = Registry(directory)
        self.store.pair_database = registry.path
        with self.assertRaises(Fault) as denied:
            self.store.handle("backend", "GET", "/api/dispatch", paired=(registry, {"actor": "backend"}))
        self.assertEqual(denied.exception.status, 403)
        def order(actor):
            return self.store.handle("owner", "POST", "/api/dispatch", self.payload | {"target": actor, "key": actor})
        for actor, follow in (("repeat-peer", 0), ("only-once", None)):
            code = registry.issue(actor, "demo", self.tid, "initial-task", follow)
            with self.assertRaises(Fault):
                order(actor)
            registry.exchange(dict(device=secrets.token_urlsafe(32), access=secrets.token_urlsafe(32), code=code), True)
        with self.assertRaises(Fault):
            order("only-once")
        self.assertTrue(order("repeat-peer")["id"])
        registry.revoke("repeat-peer")
        with self.assertRaises(Fault):
            order("repeat-peer")

    def test_unverified_channel_reply_belongs_to_one_visible_task_and_is_not_a_receipt(self):
        task = self.store.handle("owner", "POST", "/api/dispatch", self.payload)["id"]
        api = lambda: self.store.handle("owner", "GET", "/api/dispatch")
        self.assertEqual(api()["channel_replies"], [])
        directory = self.state / "pages-proof"
        directory.mkdir()
        with closing(sqlite3.connect(directory / "pages.sqlite")) as source:
            source.execute("""CREATE TABLE pages_ticket(actor,task,thread,message,delivered_at,
                challenge,mailbox,page,provider_author,conversation)""")
            self.assertEqual(api()["channel_replies"], [])
            source.execute("CREATE TABLE pages_observed_reply(actor,task,reference,text,at)")
            public_text, at = "  工单上的原文。\r\n第二行。", "2026-12-01T03:19:18Z"
            with source:
                for member in ("backend", "other"):
                    source.execute("INSERT INTO pages_ticket VALUES(?,?,?,NULL,NULL,?,?,?,?,?)",
                                   (member, task, self.tid, "private-challenge", "private-path",
                                    "private-page", "private-author", "private-conversation"))
                    source.execute("INSERT INTO pages_observed_reply VALUES(?,?,?,?,?)", (
                        member, task, "private-reference", public_text if member == "backend" else "其他成员", at))
            view = api()
            row, = view["channel_replies"]
            self.assertEqual(row, {"thread_id": self.tid, "task_id": task, "text": public_text, "at": at,
                                  "source": "ChatGPT Space", "status": "unverified"})
            self.assertEqual(view["exchanges"][0]["answered"], 0)
            with self.assertRaises(Fault):
                self.store.handle("backend", "GET", "/api/dispatch")
            with closing(self.store._connect()) as db, db:
                db.execute("UPDATE threads SET scope='other' WHERE id=?", (self.tid,))
            self.assertEqual(api()["channel_replies"], [])
            with closing(self.store._connect()) as db, db:
                db.execute("UPDATE threads SET scope='demo' WHERE id=?", (self.tid,))
            with source:
                source.execute("UPDATE pages_ticket SET message='provider-message' WHERE actor='backend'")
            self.assertEqual(api()["channel_replies"], [])

    def test_exchange_requires_a_dispatch_and_its_recipients_reply_in_the_same_thread(self):
        def send(key, question):
            return self.store.handle("owner", "POST", "/api/dispatch", self.payload | {
                "key": key, "question": question})["id"]

        def view():
            return self.store.handle("owner", "GET", "/api/dispatch")["exchanges"]

        first = send("one", "这次联调的第一题")
        job = self.store.handle("backend", "POST", "/api/claim", {})["task"]
        for state in ("running", "succeeded"):
            self.store.handle("backend", "POST", f"/api/tasks/{first}/events", {
                "key": state, "lease": job["lease"], "status": state, "text": "第一题的回执"})
        second = send("two", "第二题还没完成")
        with closing(self.store._connect()) as db, db:
            self.store._message(db, self.tid, "succeeded", "relay", "系统转述", target="owner", task=second)
            self.store._message(db, self.tid, "chat", "backend", "尚在讨论", target="owner", task=second)
        route, = view()
        self.assertEqual((route["sent"], route["answered"], route["last_task_id"],
                          route["last_answer_task_id"]), (2, 1, second, first))
        self.assertEqual((route["sender"], route["recipient"], route["thread_id"]),
                         ("owner", "backend", self.tid))
        with closing(self.store._connect()) as db, db:
            db.execute("UPDATE threads SET scope='other' WHERE id=?", (self.tid,))
        self.assertEqual(view(), [])
