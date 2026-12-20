import json
from datetime import datetime, timedelta, timezone
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
import uuid
import secrets
from unittest.mock import patch

from desk import chat_window, handoff_route, owner_chat
from desk.worker import Catalog
from desk.cloud_worker import prepare_mailbox
from desk.pair_client import private_directory


class HandoffRouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "本机仓库"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.project = self.repo / "client"
        self.project.mkdir()
        self.sid, self.post, self.other = [str(uuid.uuid4()) for _ in range(3)]
        self.entries = [
            {"scope": "demo", "alias": "RelayDesk", "hints": ["接单中继"], "path": str(self.project)},
            {"scope": "demo", "alias": "Atlas", "path": "atlas"},
            {"scope": "other", "alias": "RelayDesk", "path": "other"},
        ]
        self.thread = {"id": self.sid, "cwd": str(self.project), "name": "重启后的接单方式"}
        self.chats = [self.thread]
        self.env = patch.dict(os.environ, {"CODEX_THREAD_ID": self.sid})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.rpc = patch("desk.codex_reader._rpc", side_effect=self.read_native).start()
        self.addCleanup(patch.stopall)

    def read_native(self, path, method, params):
        self.assertEqual(Path(path), self.project)
        if method == "thread/list":
            self.assertEqual(params["cwd"], str(self.project))
            return {"result": {"data": self.chats, "nextCursor": None}}
        self.assertEqual(method, "thread/read")
        self.assertFalse(params["includeTurns"])
        return {"result": {"thread": next(t for t in self.chats if t["id"] == params["threadId"])}}

    def route(self, task="恢复 Windows 的 RelayDesk 接单", home=None):
        path = self.root / "catalog.json"
        path.write_text(json.dumps({"projects": self.entries}), encoding="utf-8")
        return handoff_route.route(Catalog(path), "demo", task, self.post, self.root, home)

    def bind_owner(self):
        with closing(owner_chat.journal(self.root)) as db, db:
            db.execute("INSERT INTO bindings VALUES(?,?,?,?)",
                       (owner_chat.digest(["owner-chat", self.sid]), self.post, 8765, 0))

    def test_existing_bound_active_chat_and_git_project(self):
        self.bind_owner()
        self.thread["status"] = {"type": "active"}
        found = self.route("核查  接单中继 的状态。")
        self.assertEqual(found["repo_root"], str(self.repo))
        self.assertEqual(found["project_dir"], str(self.project))
        self.assertEqual(found["session"], self.sid)
        self.assertEqual(found["session_source"], "current-chat-bound-to-post")
        self.assertTrue(found["current_chat"])
        self.assertEqual(self.rpc.call_count, 1)

    def test_conversation_without_alias_uses_only_one_bound_and_verified_project_pin(self):
        self.entries[0]["codex_session"] = self.sid
        self.entries[-1]["alias"] = "PrivateOther"
        with patch.dict(os.environ, {"CODEX_THREAD_ID": ""}):
            with self.assertRaises(handoff_route.Undecided):
                self.route("你收到消息了吗？")
            self.bind_owner()
            found = self.route("你收到消息了吗？")
            self.assertEqual((found["session"], found["project_dir"], found["matched"]),
                             (self.sid, str(self.project), []))
            with self.assertRaises(handoff_route.Undecided):
                self.route("请处理 PrivateOther")
            with self.assertRaises(handoff_route.Undecided):
                self.route(r"请核查 C:\Users\example\elsewhere\project")
            self.thread["cwd"] = str(self.root)
            with self.assertRaises(handoff_route.Undecided):
                self.route("在吗？")
            self.thread["cwd"] = str(self.project)
            with closing(owner_chat.journal(self.root)) as db, db:
                db.execute("INSERT INTO bindings VALUES(?,?,?,?)", (owner_chat.digest(["owner-chat", self.other]),
                                                                     self.post, 8765, 0))
            with self.assertRaises(handoff_route.Undecided):
                self.route("在吗？")

    def test_multiple_projects_and_false_substrings_do_not_guess(self):
        for task in ["Atlas 和 RelayDesk 的比较", "otherRELAYDESK", "请处理 C:\\Users\\example\\demo-chat"]:
            with self.subTest(task=task), self.assertRaises(handoff_route.Undecided):
                self.route(task)
        self.rpc.assert_not_called()

    def test_duplicate_checkout_resolved_only_by_verified_bound_cwd(self):
        old = self.root / "older-checkout"
        old.mkdir()
        self.entries.append({"scope": "demo", "alias": "older", "hints": ["RelayDesk"], "path": str(old)})
        with self.assertRaises(handoff_route.Undecided):
            self.route()
        self.rpc.assert_not_called()
        self.bind_owner()
        found = self.route()
        self.assertEqual((found["project_dir"], found["session"]), (str(self.project), self.sid))
        self.assertEqual(self.rpc.call_count, 1)
        with self.assertRaises(handoff_route.Undecided):
            self.route("RelayDesk 的接单中继和 older 项目")
        self.assertEqual(self.rpc.call_count, 1)
        self.thread["cwd"] = str(self.root)
        with self.assertRaises(handoff_route.Undecided):
            self.route()

    def test_bound_intake_chat_can_route_to_a_different_authorized_project(self):
        self.bind_owner()
        intake = dict(self.thread, cwd=str(self.root))
        self.thread = dict(self.thread, id=self.other)
        self.chats = [intake, self.thread]
        found = self.route()
        self.assertEqual(found["session"], self.other)
        self.assertFalse(found["current_chat"])

    def test_background_route_needs_matching_registered_session_and_post_binding(self):
        self.entries.append({"scope": "demo", "alias": "archive", "hints": ["RelayDesk"], "path": "archive"})
        self.entries[0]["codex_session"] = self.sid
        with patch.dict(os.environ, {"CODEX_THREAD_ID": ""}):
            with self.assertRaises(handoff_route.Undecided):
                self.route()
            self.bind_owner()
            found = self.route()
            self.assertEqual(found["session_source"], "registered-chat-bound-to-post")
            self.assertEqual(found["session"], self.sid)
            self.assertFalse(found["current_chat"])

    def test_only_chat_and_title_ambiguity(self):
        self.assertEqual(self.route()["session_source"], "only-project-chat")
        self.chats.append({"id": self.other, "cwd": str(self.project), "name": "原帖 UI"})
        with self.assertRaises(handoff_route.Undecided):
            self.route()
        found = self.route("RelayDesk，重启后的接单方式")
        self.assertEqual((found["session_source"], found["session"]), ("chat-title", self.sid))

    def test_changed_native_cwd_refused_with_explicit_catalog_pin(self):
        self.entries[0]["codex_session"] = self.sid
        self.thread["cwd"] = str(self.repo)
        with self.assertRaises(handoff_route.Undecided):
            self.route()

    def test_windows_device_binding_survives_a_new_caller(self):
        home = self.root / "member"
        home.mkdir()
        (home / "device.json").write_text('{"device":"test-key","scope":"demo"}', encoding="utf-8")
        with closing(sqlite3.connect(home / "chat-window.sqlite")) as db, db:
            db.executescript(chat_window.SCHEMA)
            db.execute("INSERT INTO binding VALUES(1,?,?,?,?)",
                       (chat_window.digest(self.sid), chat_window.digest("test-key"), self.post, "mailbox"))
        self.chats.append({"id": self.other, "cwd": str(self.project), "name": "控制台"})
        with patch.dict(os.environ, {"CODEX_THREAD_ID": self.other}):
            found = self.route(home=home)
        self.assertEqual(found["session"], self.sid)
        self.assertFalse(found["current_chat"])
        self.assertEqual(found["session_source"], "chat-bound-to-post")
        (home / "device.json").write_text('{"device":"different","scope":"demo"}', encoding="utf-8")
        with self.assertRaises(handoff_route.Undecided):
            self.route(home=home)
        (home / "device.json").write_text('{"device":"test-key","scope":"other"}', encoding="utf-8")
        with self.assertRaisesRegex(handoff_route.Undecided, "授权范围"):
            self.route(home=home)

    def test_incomplete_candidate_set_requires_local_choice(self):
        self.rpc.side_effect = None
        self.rpc.return_value = {"result": {"data": self.chats, "nextCursor": "another-page"}}
        with self.assertRaises(handoff_route.Undecided):
            self.route()

    def test_exact_session_title_on_a_later_page(self):
        target = dict(self.thread, id=self.other, name="邮件集成")
        self.rpc.side_effect = [
            {"result": {"data": [self.thread], "nextCursor": "next"}},
            {"result": {"data": [target], "nextCursor": None}},
            {"result": {"thread": target}},
        ]
        result = self.route("RelayDesk 的邮件集成")
        self.assertEqual((result["session_source"], result["session"]), ("chat-title", self.other))
        self.assertEqual(self.rpc.call_args_list[1].args[2]["cursor"], "next")

    def test_normal_mailbox_next_uses_local_scope_and_does_not_change_the_reply(self):
        self.route()  # Write this receiver's catalog.
        home, mailbox = self.root / "member", self.root / "mail"
        private_directory(home)
        actor = "sample-agent"
        prepare_mailbox(mailbox, actor)
        task = str(uuid.uuid4())
        request = {"v": 1, "actor": actor, "thread": self.post, "task": task, "stage": "direct",
                   "prompt": "RelayDesk 交接", "challenge": secrets.token_urlsafe(32),
                   "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
        (mailbox / "requests" / (task + ".json")).write_text(json.dumps(request), encoding="utf-8")
        device = {"actor": actor, "device": "test-key"}
        device_file = home / "device.json"
        device_file.write_text(json.dumps(device), encoding="utf-8")
        cmd = ["--actor", actor, "--home", str(home), "--mailbox", str(mailbox)]
        chat_window.main(cmd + ["bind", "--post", self.post])
        routed = cmd + ["next", "--catalog", str(self.root / "catalog.json")]
        row = chat_window.main(routed)["requests"][0]
        self.assertEqual(row["local_route"]["status"], "needs-context")
        device_file.write_text(json.dumps(device | {"scope": "demo"}), encoding="utf-8")
        row = chat_window.main(routed)["requests"][0]
        self.assertEqual((row["local_route"]["session"], row["local_route"]["scope"]), (self.sid, "demo"))
        chat_window.main(cmd + ["reply", "--task", task, "--text", "已收到"])
        answer = json.loads((mailbox / "replies" / (task + ".json")).read_text(encoding="utf-8"))
        self.assertNotIn("local_route", answer)
        self.assertEqual(answer["text"], "已收到")


if __name__ == "__main__":
    unittest.main()
