from contextlib import closing
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from desk.chat_window import main
from desk.cloud_actor import Mailbox, MailboxError
from desk.local_receipt import mailbox_receipt
from desk.cloud_worker import prepare_mailbox
from desk.pair_client import private_directory


class ChatWindowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.actor = "sample-codex"
        self.home = root / "device"
        private_directory(self.home)
        self.folder = prepare_mailbox(root / "inbox", self.actor)
        self.session, self.post, self.task = (str(uuid4()) for _ in range(3))
        self.device = secrets.token_urlsafe(32)
        (self.home / "device.json").write_text(json.dumps({"actor": self.actor, "device": self.device}))
        self.request = dict(v=1, actor=self.actor, thread=self.post, task=self.task,
                            challenge=secrets.token_urlsafe(32), prompt="请用一句话回答。", stage="direct",
                            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())
        self.write(self.request)
        self.env = patch.dict(os.environ, CODEX_THREAD_ID=self.session)
        self.env.start()
        self.addCleanup(self.env.stop)

    def write(self, data):
        (self.folder / "requests" / (data["task"] + ".json")).write_text(json.dumps(data), encoding="utf-8")

    def run_window(self, *args):
        return main(["--actor", self.actor, "--home", str(self.home), "--mailbox", str(self.folder), *args])

    def test_reads_only_selected_post_and_submits_exact_text(self):
        self.write(self.request | {"thread": str(uuid4()), "task": str(uuid4()), "prompt": "其他帖材料"})
        self.run_window("bind", "--post", self.post)
        self.assertEqual(self.run_window("bind", "--post", self.post)["status"], "bound")
        with self.assertRaises(MailboxError):
            self.run_window("reply", "--task", self.task, "--text", "尚未收题")
        result = self.run_window("next", "--wait", "2")
        self.assertEqual([r["task"] for r in result["requests"]], [self.task])
        serialized = json.dumps(result, ensure_ascii=False)
        for private in [self.session, self.device, self.request["challenge"], "其他帖材料"]:
            self.assertNotIn(private, serialized)
        answer = "  我的第一句话。\n第二行。  "
        self.assertEqual(self.run_window("reply", "--task", self.task, "--text", answer)["status"], "submitted")
        written = json.loads((self.folder / "replies" / (self.task + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(written["text"], answer)
        self.assertEqual(self.run_window("next")["requests"], [])
        (self.folder / "requests" / (self.task + ".json")).unlink()
        self.assertEqual(self.run_window("reply", "--task", self.task, "--text", answer)["status"], "already-submitted")
        with self.assertRaises(MailboxError):
            self.run_window("reply", "--task", self.task, "--text", "改写")
        db = (self.home / "chat-window.sqlite").read_bytes()
        for private in [self.session, self.device, self.request["challenge"], answer]:
            self.assertNotIn(private.encode(), db)

    def test_wrong_window_device_and_rewritten_question_are_refused(self):
        self.run_window("bind", "--post", self.post)
        self.run_window("next")
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())):
            for args in [("next",), ("reply", "--task", self.task, "--text", "旁人的话"), ("unbind",),
                         ("bind", "--post", self.post)]:
                with self.assertRaises(MailboxError):
                    self.run_window(*args)
        with patch.dict(os.environ, CODEX_THREAD_ID=""):
            with self.assertRaises(MailboxError):
                self.run_window("next")
        self.write(self.request | {"prompt": "内容被改变"})
        for args in [("next",), ("reply", "--task", self.task, "--text", "原话")]:
            with self.assertRaises(MailboxError):
                self.run_window(*args)
        self.assertFalse(list((self.folder / "replies").glob("*.json")))
        self.run_window("unbind")
        with self.assertRaises(MailboxError):
            self.run_window("next")
        self.run_window("bind", "--post", str(uuid4()))
        (self.home / "device.json").write_text(json.dumps({"actor": self.actor, "device": secrets.token_urlsafe(32)}))
        with self.assertRaises(MailboxError):
            self.run_window("next")


    def test_offline_receipt_keeps_window_actor_body_and_times_separate(self):
        self.run_window("bind", "--post", self.post)
        self.run_window("next")
        checked = self.run_window("receipt", "--task", self.task)
        self.assertEqual(checked["local_status"], "received-no-window-submission")
        answer = "  原文保留换行。\n二。  "
        self.run_window("reply", "--task", self.task, "--text", answer)
        (self.folder / "requests" / (self.task + ".json")).unlink()
        record = self.run_window("receipt", "--task", self.task)
        self.assertEqual((record["actor"], record["thread"], record["text"]), (self.actor, self.post, answer))
        self.assertIsNotNone(datetime.fromisoformat(record["submitted_at"]).utcoffset())
        self.assertIsNone(record["relay_receipt"])
        retry = self.run_window("reply", "--task", self.task, "--text", answer)
        self.assertEqual(retry["status"], "already-submitted")
        self.assertEqual(self.run_window("receipt", "--task", self.task)["submitted_at"], record["submitted_at"])
        exported = json.dumps(record, ensure_ascii=False)
        for secret in [self.session, self.device, self.request["challenge"]]:
            self.assertNotIn(secret, exported)
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())):
            with self.assertRaises(MailboxError):
                self.run_window("receipt", "--task", self.task)
        box = Mailbox(self.folder, self.actor)
        mailbox = mailbox_receipt(box, self.task)
        self.assertEqual((mailbox["text"], mailbox["source"], mailbox["submitted_at"]), (answer, "member-mailbox", None))
        self.assertIsNotNone(mailbox["reply_file_modified_at"])
        result = self.folder / "replies" / (self.task + ".json")
        changed = json.loads(result.read_text()) | {"text": "已改动"}
        result.write_text(json.dumps(changed))
        with self.assertRaises(MailboxError):
            self.run_window("receipt", "--task", self.task)

    def test_old_client_recovery_from_worker_or_digest_without_creating_receipt_time(self):
        self.run_window("bind", "--post", self.post)
        self.run_window("next")
        answer = "旧版的回答"
        self.run_window("reply", "--task", self.task, "--text", answer)
        with closing(sqlite3.connect(self.home / "chat-window.sqlite")) as db, db:
            db.execute("DROP TABLE local_submissions")
        (self.folder / "replies" / (self.task + ".json")).unlink()
        (self.folder / "requests" / (self.task + ".json")).unlink()
        record = self.run_window("receipt", "--task", self.task)
        self.assertEqual(record["local_status"], "window-submitted-digest-only")
        self.assertIsNone(record["text"])
        self.assertIsNone(record["submitted_at"])
        self.assertFalse((self.home / "worker.sqlite").exists())
        from desk.cloud_worker import SCHEMA
        with closing(sqlite3.connect(self.home / "worker.sqlite")) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO cloud_exchange(task,thread,actor,folder,published,event,closed) VALUES(?,?,?,?,1,?,1)",
                       (self.task, self.post, self.actor, str(self.folder.resolve()),
                        json.dumps({"status": "succeeded", "text": answer})))
        record = self.run_window("receipt", "--task", self.task)
        self.assertEqual(record["text"], answer)
        self.assertTrue(record["local_bridge"]["closed_locally"])
        self.assertIsNone(record["relay_receipt"])
        with closing(sqlite3.connect(self.home / "chat-window.sqlite")) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='local_submissions'").fetchone())

    def test_reply_text_file_and_utf8_bom_preserve_chinese_and_reject_gbk(self):
        self.run_window("bind", "--post", self.post)
        self.run_window("next")
        answer = "已确认 Avalon v1.0 全部功能已就绪，Windows 端运行正常。\n第二行中文与标点：（）【】"
        gbk_file = self.home.parent / "reply-gbk.txt"
        gbk_file.write_bytes(answer.encode("gb18030"))
        with self.assertRaisesRegex(MailboxError, "UTF-8"):
            self.run_window("reply", "--task", self.task, "--text-file", str(gbk_file))
        fake_stdin = io.TextIOWrapper(io.BytesIO(answer.encode("gb18030")), encoding="latin-1")
        with patch.object(sys, "stdin", fake_stdin):
            with self.assertRaisesRegex(MailboxError, "UTF-8"):
                self.run_window("reply", "--task", self.task)
        if os.name == "posix":
            link = self.home.parent / "reply-link.txt"
            link.symlink_to(gbk_file)
            with self.assertRaises(MailboxError):
                self.run_window("reply", "--task", self.task, "--text-file", str(link))
        utf8_bom_file = self.home.parent / "reply-utf8-bom.txt"
        utf8_bom_file.write_bytes(b"\xef\xbb\xbf" + answer.encode("utf-8"))
        self.assertEqual(self.run_window("reply", "--task", self.task, "--text-file", str(utf8_bom_file))["status"],
                         "submitted")
        written = json.loads((self.folder / "replies" / (self.task + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(written["text"], answer)
        self.assertFalse(written["text"].startswith("\ufeff"))
        # Re-submitting identical Chinese text with UTF-8 BOM over stdin stays idempotent.
        bom_stdin = io.TextIOWrapper(io.BytesIO(b"\xef\xbb\xbf" + answer.encode("utf-8")), encoding="latin-1")
        with patch.object(sys, "stdin", bom_stdin):
            self.assertEqual(self.run_window("reply", "--task", self.task)["status"], "already-submitted")

    def test_cli_subprocess_preserves_chinese_under_ascii_locale(self):
        self.run_window("bind", "--post", self.post)
        env = dict(os.environ, CODEX_THREAD_ID=self.session, LC_ALL="C", LANG="C")
        next_run = subprocess.run(
            [sys.executable, "-m", "desk.chat_window", "--actor", self.actor,
             "--home", str(self.home), "--mailbox", str(self.folder), "next"],
            env=env, capture_output=True, timeout=10)
        self.assertEqual(next_run.returncode, 0, next_run.stderr.decode("utf-8", "replace"))
        inbox = json.loads(next_run.stdout.decode("utf-8"))
        self.assertEqual(inbox["requests"][0]["prompt"], "请用一句话回答。")
        answer = "已确认 Avalon v1.0：中文原话在 C locale 下完整无损。"
        reply_file = self.home.parent / "reply-cli.txt"
        reply_file.write_bytes(answer.encode("utf-8"))
        reply_run = subprocess.run(
            [sys.executable, "-m", "desk.chat_window", "--actor", self.actor,
             "--home", str(self.home), "--mailbox", str(self.folder),
             "reply", "--task", self.task, "--text-file", str(reply_file)],
            env=env, capture_output=True, timeout=10)
        self.assertEqual(reply_run.returncode, 0, reply_run.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(reply_run.stdout.decode("utf-8"))["status"], "submitted")
        written = json.loads((self.folder / "replies" / (self.task + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(written["text"], answer)
