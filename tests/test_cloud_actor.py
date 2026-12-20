from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from desk.cloud_actor import ExpiredRequest, Mailbox, MailboxError


class CloudActorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "member"
        if os.name == "nt":
            from desk.pair_client import private_directory
            private_directory(self.root)
        else:
            self.root.mkdir(mode=0o700)
        for name in ("requests", "replies"):
            (self.root / name).mkdir(mode=0o700)
        (self.root / ".relaydesk-member.json").write_text('{"v":1,"actor":"guest"}', encoding="utf-8")
        self.task = str(uuid.uuid4())
        self.challenge = secrets.token_urlsafe(32)
        self.request_path = self.root / "requests" / (self.task + ".json")
        self.result_path = self.root / "replies" / (self.task + ".json")
        self.request = dict(v=1, actor="guest", thread=str(uuid.uuid4()), task=self.task, challenge=self.challenge,
                            stage="direct", prompt="请给出你自己的简短意见。", expires_at=self.expiry(5))
        self.save_request()
        self.box = Mailbox(self.root, "guest")

    def expiry(self, minutes):
        return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()

    def save_request(self, **fields):
        self.request_path.write_text(json.dumps(self.request | fields), encoding="utf-8")

    def cli(self, *args, stdin=b""):
        cmd = [sys.executable, "-m", "desk.cloud_actor", "--mailbox", str(self.root), "--actor", "guest", *args]
        return subprocess.run(cmd, input=stdin, capture_output=True, timeout=10)

    def test_cli_submits_verbatim_text_and_repeated_reply_is_idempotent(self):
        # A private Git checkout will not contain its empty replies directory yet.
        (self.root / "replies").rmdir()
        self.assertEqual(json.loads(self.cli("read").stdout), [self.request])
        self.assertFalse((self.root / "replies").exists())
        self.assertEqual(json.loads(self.cli("read", "--task", self.task).stdout), self.request)
        args = ("reply", "--task", self.task, "--challenge", self.challenge)
        text = "  第一行按原文。\r\n第二行有尾空格。  \n"
        submitted = self.cli(*args, stdin=text.encode())
        self.assertEqual(submitted.returncode, 0, submitted.stderr)
        self.assertEqual(json.loads(submitted.stdout), {"status": "submitted"})
        delivered = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual(delivered, {k: self.request[k] for k in ("v", "actor", "task", "thread", "challenge")}
                         | {"text": text})
        (self.root / "my-response.txt").write_bytes(text.encode())
        retry = self.cli(*args, "--file", "my-response.txt")
        self.assertEqual(json.loads(retry.stdout), {"status": "already-submitted"})
        self.assertEqual(self.cli(*args, stdin=b"different").returncode, 2)
        self.assertEqual(json.loads(self.cli("read").stdout), [])
        self.assertEqual(self.result_path.read_bytes(), json.dumps(delivered, ensure_ascii=False,
                         separators=(",", ":")).encode())

    def test_offline_receipt_cli_distinguishes_existing_file_from_missing_history(self):
        text = "专属邮箱的原文。"
        self.box.reply(self.task, self.challenge, text)
        self.request["expires_at"] = self.expiry(-5)
        self.save_request()
        local = self.cli("receipt", "--task", self.task)
        self.assertEqual(local.returncode, 0)
        view = json.loads(local.stdout)
        self.assertEqual((view["source"], view["thread"], view["text"]),
                         ("member-mailbox", self.request["thread"], text))
        self.assertIsNone(view["submitted_at"])
        self.assertNotIn(self.challenge.encode(), local.stdout)
        self.request_path.unlink()
        self.result_path.unlink()
        self.assertEqual(json.loads(self.cli("receipt", "--task", self.task).stdout)["local_status"], "no-local-record")

    def test_concurrent_distinct_replies_leave_one_complete_answer(self):
        def send(text):
            try:
                return self.box.reply(self.task, self.challenge, text)
            except MailboxError:
                return "conflict"
        texts = ["甲的答复", "乙的答复", "丙的答复"]
        with ThreadPoolExecutor(max_workers=len(texts)) as pool:
            states = list(pool.map(send, texts))
        self.assertCountEqual(states, ["submitted", "conflict", "conflict"])
        winner = texts[states.index("submitted")]
        self.assertEqual(json.loads(self.result_path.read_text(encoding="utf-8"))["text"], winner)
        self.assertEqual(list(self.result_path.parent.glob(".answer-*")), [])

    def test_cli_treats_a_leading_dash_in_a_full_challenge_as_data(self):
        challenge = "-" + "A" * 42
        self.save_request(challenge=challenge)
        base = ("reply", "--task", self.task)
        missing = self.cli(*base, "--challenge", "--file", "answer.txt")
        self.assertEqual(missing.returncode, 2)
        self.assertFalse(self.result_path.exists())
        first = self.cli(*base, "--challenge", challenge, stdin=b"same")
        self.assertEqual(first.returncode, 0, first.stderr)
        retry = self.cli(*base, "--challenge=" + challenge, stdin=b"same")
        self.assertEqual(json.loads(retry.stdout), {"status": "already-submitted"})

    def test_wrong_member_expiry_withdrawal_and_changed_challenge(self):
        with self.assertRaises(MailboxError):
            Mailbox(self.root, "different-member")
        self.save_request(actor="someone-else")
        with self.assertRaises(MailboxError):
            self.box.pending()
        self.save_request(expires_at=self.expiry(-1))
        self.assertEqual(self.box.pending(), [])
        with self.assertRaises(ExpiredRequest):
            self.box.reply(self.task, self.challenge, "过期答复")
        self.save_request(challenge=secrets.token_urlsafe(32))
        with self.assertRaises(MailboxError):
            self.box.reply(self.task, self.challenge, "旧单答复")
        self.save_request()
        self.request_path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.box.reply(self.task, self.challenge, "已撤回的任务")
        self.assertFalse(self.result_path.exists())

    def test_recheck_before_publication_and_do_not_emit_credentials(self):
        for text in (" ", "x" * 4001, "Bearer synthetic-example", self.challenge):
            with self.assertRaises(MailboxError):
                self.box.reply(self.task, self.challenge, text)
        with patch.object(self.box, "request", side_effect=[self.request, self.request | {"prompt": "新问题"}]):
            with self.assertRaises(MailboxError):
                self.box.reply(self.task, self.challenge, "旧单答复")
        self.assertFalse(self.result_path.exists())
        self.assertEqual(list((self.root / "replies").iterdir()), [])

    def test_file_boundary_and_json_shape(self):
        for path in ("../other.txt", ".relaydesk-member.json", "requests/" + self.request_path.name):
            with self.assertRaises(MailboxError):
                self.box.answer_file(path)
        for task in ("../../outside", self.task.upper()):
            with self.assertRaises(MailboxError):
                self.box.request(task)
        for fields in ({"v": True}, {"other": True}, {"stage": []}, {"expires_at": "2030-01-01T00:00:00"}):
            self.save_request(**fields)
            with self.assertRaises(MailboxError):
                self.box.request(self.task)
        self.request_path.write_text('{"v":1,"v":2}', encoding="utf-8")
        with self.assertRaises(MailboxError):
            self.box.request(self.task)

    @unittest.skipUnless(os.name == "posix", "POSIX mode and symlink checks")
    def test_unsafe_paths_and_nonprivate_root_are_rejected(self):
        target = self.root.parent / "other.txt"
        target.write_text("outside", encoding="utf-8")
        (self.root / "answer.txt").symlink_to(target)
        with self.assertRaises(MailboxError):
            self.box.answer_file("answer.txt")
        self.root.chmod(0o755)
        with self.assertRaises(MailboxError):
            Mailbox(self.root, "guest")

    def test_cli_reply_handles_utf8_bom_and_rejects_non_utf8(self):
        args = ("reply", "--task", self.task, "--challenge", self.challenge)
        text = "已确认 Avalon v1.0，Windows PowerShell UTF-8 BOM 测试。\n第二行。"
        bad = self.cli(*args, stdin=text.encode("gb18030"))
        self.assertEqual(bad.returncode, 2)
        self.assertFalse(self.result_path.exists())
        submitted = self.cli(*args, stdin=b"\xef\xbb\xbf" + text.encode("utf-8"))
        self.assertEqual(submitted.returncode, 0, submitted.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(submitted.stdout.decode("utf-8")), {"status": "submitted"})
        delivered = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual(delivered["text"], text)
        (self.root / "bom-answer.txt").write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
        retry = self.cli(*args, "--file", "bom-answer.txt")
        self.assertEqual(retry.returncode, 0, retry.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(retry.stdout.decode("utf-8")), {"status": "already-submitted"})
