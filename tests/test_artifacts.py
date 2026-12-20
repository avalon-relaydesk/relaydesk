"""Local-only artifact reads against an isolated RelayDesk database."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from desk import artifacts
from desk.store import Fault, Store


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.owner = {"role": "user", "is_owner": True, "scopes": ["alpha", "beta"]}
        self.store = Store(self.root / "central.sqlite", {
            "operator": self.owner,
            "observer": {"role": "user", "scopes": ["alpha"]},
            "guest": {"role": "user", "member_kind": "collaborator", "scopes": []},
            "bot": {"role": "agent", "scopes": ["alpha"]},
        })
        self.server = SimpleNamespace(store=self.store, worker_only=False)
        self.thread = self.post("/api/threads", title="交付验收", scope="alpha")["id"]

    def post(self, path, actor="operator", **payload):
        return self.store.handle(actor, "POST", path, {"key": str(uuid4()), **payload})

    def record(self, thread=None, actor="bot", kind="succeeded", target=None, **details):
        with closing(self.store._connect()) as db:
            return self.store._message(db, thread or self.thread, kind, actor, "other text",
                                       target=target, details=details)

    def read(self, message=None, *, actor="operator", query="", method="GET"):
        path = "/api/artifacts" if message is None else "/api/artifacts/" + message
        return artifacts.handle(self.server, actor, method, path, query)

    def expect_fault(self, status, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            self.read(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)

    def test_real_task_result_exposes_only_delivery_fields_and_preserves_format(self):
        task = self.post(f"/api/threads/{self.thread}/tasks", target="bot", goal="出具报告", hint="项目",
                         action="inspect", version="v1", acceptance="答复")["id"]
        lease = self.post("/api/claim", "bot")["task"]["lease"]
        path = f"/api/tasks/{task}/events"
        self.post(path, "bot", lease=lease, status="running", text="正在处理")
        content = "  # 原文\n结果 🐳\r\n"
        message = self.post(path, "bot", lease=lease, status="succeeded", text="secret result",
                            details={"artifact_body": content, "artifact_name": "报告.md", "artifact": "digest",
                                     "project": "Studio", "verification": "internal", "session": "private"})["id"]
        page = self.read()
        self.assertIsNone(page["next_cursor"])
        item, = page["items"]
        self.assertEqual(item, {"id": message, "thread_id": self.thread, "thread_title": "交付验收",
                                "scope": "alpha", "actor": "bot", "task_id": task, "at": item["at"],
                                "project": "Studio", "name": "报告.md", "has_body": True})
        self.assertTrue(item["at"])
        self.assertEqual(self.read(message), {"item": item | {"body": content, "reference": "digest"}})

    def test_reference_is_inert_even_when_it_names_a_real_file(self):
        file = self.root / "unrelated.txt"
        file.write_text("private file", encoding="utf-8")
        ref = self.record(artifact=str(file), artifact_body={"nested": "ignored"}, artifact_name=42)
        body = self.record(artifact_body="<script>alert('literal')</script>", artifact=["ignored"], project=7)
        with patch("builtins.open", side_effect=AssertionError("unexpected file read")), \
                patch("pathlib.Path.open", side_effect=AssertionError("unexpected path read")):
            page = self.read()
            self.assertNotIn(file.name, json.dumps(page))
            first, second = page["items"]
            self.assertEqual((first["project"], first["name"], first["has_body"]), ("", "receipt.txt", True))
            self.assertEqual((second["name"], second["has_body"]), ("成果引用", False))
            self.assertEqual(self.read(ref)["item"], second | {"body": None, "reference": str(file)})
            self.assertEqual(self.read(body)["item"], first | {"body": "<script>alert('literal')</script>",
                                                               "reference": ""})

    def test_search_uses_only_public_metadata_and_literal_terms(self):
        msg = self.record(artifact_name="报告_100%.md", project="Straße", artifact_body="unique-body",
                          artifact="opaque-ref", verification="private")
        for query in ("报告", "交付", "BOT", "ALPHA", "STRASSE", "_100%"):
            with self.subTest(query=query):
                page = self.read(query=urlencode({"q": query, "actor": "bot"}))
                self.assertEqual([item["id"] for item in page["items"]], [msg])
        for query in ("unique-body", "other text", "private", "opaque-ref", "%_", "' or 1=1"):
            with self.subTest(query=query):
                self.assertEqual(self.read(query=urlencode({"q": query}))["items"], [])
        self.assertEqual(self.read(query="actor=bo")["items"], [])

    def test_cursor_is_stable_and_must_match_visible_artifact_and_filters(self):
        oldest = self.record(artifact_body="one", project="shared")
        other = self.record(artifact_body="skip", project="other")
        user = self.record(artifact="ref", actor="operator", project="shared")
        latest = self.record(artifact="two", project="shared")
        blank = self.record(artifact_body=" \n\t")
        query = "limit=1&q=shared&actor=bot"
        head = self.read(query=query)
        self.assertEqual(head["next_cursor"], latest)
        self.assertEqual([item["id"] for item in head["items"]], [latest])
        self.record(artifact_body="new", project="shared")
        tail = self.read(query=query + "&before=" + latest)
        self.assertIsNone(tail["next_cursor"])
        self.assertEqual([item["id"] for item in tail["items"]], [oldest])
        for cursor in (other, user, blank, str(uuid4())):
            self.expect_fault(400, query=query + "&before=" + cursor)

    def test_page_limits_and_last_page(self):
        ids = [self.record(artifact=str(n)) for n in range(51)]
        self.assertEqual(self.read()["next_cursor"], ids[-24])
        first = self.read(query="limit=50")
        self.assertEqual([item["id"] for item in first["items"]], ids[:0:-1])
        self.assertEqual(first["next_cursor"], ids[1])
        self.assertIsNone(self.read(query="limit=1&before=" + ids[1])["next_cursor"])

    def test_private_messages_and_removed_scopes_are_inaccessible(self):
        thread = self.post("/api/threads", title="已撤回的范围", scope="beta")["id"]
        lost = self.record(thread=thread, artifact_body="revoked")
        hidden = self.record(kind="clarification", target="observer", artifact_body="private")
        visible = self.record(kind="clarification", target="operator", artifact_body="mine")
        self.assertEqual(self.read(lost)["item"]["scope"], "beta")
        self.owner["scopes"] = ["alpha"]
        self.assertEqual([item["id"] for item in self.read()["items"]], [visible])
        for msg in (lost, hidden):
            self.expect_fault(404, msg)
            self.expect_fault(400, query="before=" + msg)

    def test_owner_grant_and_local_surface_required_for_both_routes(self):
        msg = self.record(artifact_body="content")
        for message in (None, msg):
            for actor in ("bot", "observer", "guest", "unknown", ""):
                self.expect_fault(403, message, actor=actor)
            with patch.object(self.server, "worker_only", True):
                self.expect_fault(403, message)
            with patch.object(self.server, "authority", "localhost:8443", create=True):
                self.expect_fault(403, message)
            for invalid in ({"bound_task": {}}, {"external_task_only": True}, {"archived": True},
                            {"member_kind": "collaborator"}, {"scopes": []}, {"scopes": "alpha"}):
                with patch.dict(self.owner, invalid):
                    self.expect_fault(403, message)
        with closing(self.store._connect()) as db:
            db.execute("INSERT INTO persona_revocations VALUES ('operator','*','now')")
        self.expect_fault(403)
        self.expect_fault(403, msg)

    def test_malformed_or_unrelated_rows_do_not_block_valid_results(self):
        good = self.record(artifact_body="valid")
        for raw in ("not-json", "null", "[]", '{"artifact_name":"name only"}',
                    '{"artifact":false,"artifact_body":["x"]}', '{"nested":{"artifact_body":"x"}}',
                    '{"artifact_body":"\\u00a0\\u3000"}',
                    '{"artifact":" ","artifact_body":"\\n\\r\\t"}'):
            msg = self.record()
            with closing(self.store._connect()) as db:
                db.execute("UPDATE messages SET details=? WHERE id=?", (raw, msg))
            self.expect_fault(404, msg)
        self.assertEqual([item["id"] for item in self.read()["items"]], [good])

    def test_imported_bad_unicode_and_whitespace_match_on_both_surfaces(self):
        message = self.record()
        raw = '{"artifact_name":"bad\\ud800","artifact_body":"\\u00a0","artifact":"  literal  "}'
        with closing(self.store._connect()) as db:
            db.execute("UPDATE messages SET details=? WHERE id=?", (raw, message))
        metadata, = self.read()["items"]
        self.assertFalse(metadata["has_body"])
        detail = self.read(message)["item"]
        self.assertEqual(detail, metadata | {"body": None, "reference": "  literal  "})
        json.dumps(detail, ensure_ascii=False).encode("utf-8")

    def test_synced_message_id_round_trips_through_encoded_detail_and_cursor(self):
        old = self.record(artifact="first")
        self.store.apply_synced_message({"id": "peer:delivery", "thread_id": self.thread,
                                         "actor": "bot", "details": {"artifact_body": "second"}}, "peer")
        self.assertEqual(self.read(query="limit=1")["next_cursor"], "peer:delivery")
        self.assertEqual(self.read("peer%3Adelivery")["item"]["body"], "second")
        self.assertEqual(self.read(query="before=peer%3Adelivery")["items"][0]["id"], old)

    def test_query_and_route_validation(self):
        for query in ("limit=51", "limit=0", "limit=-1", "limit=2.0", "limit=+2", "limit=1&limit=2",
                      "before=", "before", "before=../../", "q=%fe", "q=%00", "q=%xx", "q=" + "a" * 129,
                      "actor=", "actor=a&actor=b", "actor=a%2Fb", "q=a&q=b", "unknown=x", "q=a&"):
            with self.subTest(query=query):
                self.expect_fault(400, query=query)
        for key in ("", "..", "dir/name", "%2e%2e", "a" * 129):
            self.expect_fault(404, key)
        msg = self.record(artifact_body="ok")
        self.expect_fault(400, msg, query="q=test")
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.expect_fault(405, method=method)
            self.expect_fault(405, msg, method=method)
