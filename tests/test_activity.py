from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from desk.activity import options
from desk.store import Fault, Store


class ActivityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "central.sqlite", {
            "owner": {"role": "user", "is_owner": True, "scopes": ["alpha", "beta"]},
            "observer": {"role": "user", "scopes": ["alpha"]},
            "bot": {"role": "agent", "scopes": ["alpha"]},
        })

    def post(self, path, actor="owner", **payload):
        return self.store.handle(actor, "POST", path, {"key": str(uuid4()), **payload})

    def feed(self, actor="observer", query=""):
        return self.store.handle(actor, "GET", "/api/activity", options(query))

    def test_scope_private_visibility_and_stable_cursor_across_new_events(self):
        first = self.post("/api/threads", title="共享", scope="alpha")["id"]
        second = self.post("/api/threads", title="另一个项目", scope="beta")["id"]
        chats = f"/api/threads/{first}/messages"
        oldest = self.post(chats, text="原文")["id"]
        goal = self.post(f"/api/threads/{first}/tasks", target="bot", goal="问题", hint="项目",
                         action="inspect", version="v1", acceptance="答复")
        job = self.post("/api/claim", "bot")["task"]
        private = self.post(f"/api/tasks/{goal['id']}/events", "bot", lease=job["lease"],
                            status="clarification", text="仅当事人可见")["id"]
        hidden = self.post(f"/api/threads/{second}/messages", text="其他范围")["id"]
        latest = self.post(chats, "bot", text="我的回答", parent_id=oldest)["id"]
        head = self.feed(query="limit=2")
        self.assertEqual(head["events"][0]["id"], latest)
        self.assertEqual(head["events"][0]["parent_id"], oldest)
        self.assertEqual(head["events"][0]["thread_title"], "共享")
        self.post(chats, text="翻页时的新消息")
        tail = self.feed(query="limit=2&before=" + head["next_cursor"])
        self.assertIsNone(tail["next_cursor"])
        self.assertEqual([e["id"] for e in tail["events"]], [goal["message_id"], oldest])
        self.assertTrue({private, hidden}.issubset({e["id"] for e in self.feed("owner")["events"]}))
        for cursor in (hidden, private):
            with self.assertRaises(Fault) as caught:
                self.feed(query="before=" + cursor)
            self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(Fault) as caught:
            self.feed("bot")
        self.assertEqual(caught.exception.status, 403)

    def test_rejects_invalid_pagination(self):
        for query in ("limit=101", "limit=0", "limit=aa", "limit=1&limit=2", "x=1", "before=", "before"):
            with self.subTest(query=query), self.assertRaises(Fault):
                options(query)
