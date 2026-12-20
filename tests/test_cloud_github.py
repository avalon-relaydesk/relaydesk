import base64
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from urllib import error, parse, request
import uuid

from desk.cloud_github import (
    ApiError,
    Config,
    GitHub,
    INBOX_PAGE,
    inbox,
    NoRedirect,
    Refused,
    encoded,
    fetch,
    limited_text,
    main,
    respond,
    sync,
)
from desk.cloud_worker import MEMBER_FILE, load_message, prepare_mailbox, publish_once


class Response(io.BytesIO):
    def __init__(self, url, value):
        super().__init__(json.dumps(value).encode())
        self.url = url

    def geturl(self):
        return self.url


class ContentsAPI:
    """Exercise requests on the real code path; all responses and files exist only in memory."""

    def __init__(self):
        self.repo = {
            "id": 12345,
            "full_name": "owner/guest-box",
            "private": True,
            "visibility": "private",
            "archived": False,
            "disabled": False,
        }
        self.files = {}
        self.writes = []
        self.gets = []
        self.directory_override = None
        self.drop_put = False
        self.race = False

    def open(self, req, timeout):
        url = parse.urlsplit(req.full_url)
        assert url.scheme == "https" and url.netloc == "api.github.com"
        assert req.get_header("Authorization") == "Bearer synthetic"
        prefix = "/repos/owner/guest-box"
        if url.path == prefix:
            return Response(req.full_url, self.repo)
        path = url.path.removeprefix(prefix + "/contents/")
        assert path != url.path
        method = req.get_method()
        if method == "GET":
            assert parse.parse_qs(url.query) == {"ref": ["main"]}
            self.gets.append(path)
            if path == "requests":
                entries = self.directory_override
                if entries is None:
                    entries = [
                        {
                            "path": name,
                            "name": name.split("/")[1],
                            "size": len(raw),
                            "type": "file",
                            "sha": hashlib.sha1(raw).hexdigest(),
                        }
                        for name, raw in self.files.items()
                        if name.startswith("requests/")
                    ]
                if entries:
                    return Response(req.full_url, entries)
            if path not in self.files:
                raise error.HTTPError(req.full_url, 404, "not found", None, io.BytesIO())
            raw = self.files[path]
            return Response(
                req.full_url,
                {
                    "path": path,
                    "type": "file",
                    "encoding": "base64",
                    "size": len(raw),
                    "content": base64.b64encode(raw).decode(),
                    "sha": hashlib.sha1(raw).hexdigest(),
                },
            )
        payload = json.loads(req.data)
        assert payload["branch"] == "main" and not url.query
        if method == "PUT":
            assert "sha" not in payload
            if path in self.files:
                raise error.HTTPError(req.full_url, 422, "needs sha", None, io.BytesIO())
            self.files[path] = base64.b64decode(payload["content"])
            self.writes.append((method, path))
            if self.drop_put:
                self.drop_put = False
                raise OSError("response lost")
            if self.race:
                self.race = False
                raise error.HTTPError(req.full_url, 409, "same commit won race", None, io.BytesIO())
        elif method == "DELETE":
            assert payload["sha"] == hashlib.sha1(self.files[path]).hexdigest()
            del self.files[path]
            self.writes.append((method, path))
        else:
            raise AssertionError(method)
        return Response(req.full_url, {"commit": {"sha": "0" * 40}})


class GitHubMailboxTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cfg = Config("owner/guest-box", 12345, "guest")
        self.remote = ContentsAPI()
        with patch.dict(os.environ, {"RELAY_CLOUD_GITHUB_TOKEN": "synthetic"}):
            self.repo = GitHub(self.cfg)
        self.repo.opener = self.remote
        self.repo.put_once(MEMBER_FILE, self.cfg.member(), initializing=True)
        self.mailbox = prepare_mailbox(self.root / "mailbox", "guest")
        self.dbpath = self.root / "transport.sqlite"
        self.req = {
            "v": 1,
            "actor": "guest",
            "task": str(uuid.uuid4()),
            "thread": str(uuid.uuid4()),
            "challenge": "a" * 43,
            "stage": "answer",
            "prompt": "哪个方案更容易核对？",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        self.tid = self.req["task"]
        self.request_name = "requests/" + self.tid + ".json"
        self.reply_name = "replies/" + self.tid + ".json"
        self.answer = {k: self.req[k] for k in ("v", "actor", "thread", "task", "challenge")} | {
            "text": "原文\r\n  第二行。\n"
        }
        publish_once(self.mailbox / self.request_name, self.req)

    def tick(self):
        # Each invocation reopens persistent state to exercise a complete process restart.
        with closing(sqlite3.connect(self.dbpath)) as db:
            return sync(self.repo, self.mailbox, db)

    def test_cli_inbox_outputs_one_parseable_json_result(self):
        self.tick()
        config = self.root / "github.json"
        config.write_text(
            json.dumps({"repository": "owner/guest-box", "repository_id": 12345, "actor": "guest"})
        )
        out = io.StringIO()
        with (
            patch("desk.cloud_github.GitHub", return_value=self.repo),
            patch("sys.argv", ["cloud_github", "--config", str(config), "--inbox"]),
            redirect_stdout(out),
        ):
            original = os.umask(0o077)
            try:
                self.assertEqual(main(), 0)
            finally:
                os.umask(original)
        self.assertEqual(json.loads(out.getvalue())["tasks"][0]["task"], self.tid)

    def test_inbox_discovers_without_leaking_questions_or_replaying_answers(self):
        self.assertEqual(inbox(self.repo)["tasks"], [])
        self.tick()
        for which in ("answered", "expired", "wrong-actor", "wrong-reply"):
            tid = str(uuid.uuid4())
            req = self.req | {"task": tid}
            if which == "expired":
                req["expires_at"] = "2000-01-01T00:00:00Z"
            if which == "wrong-actor":
                req["actor"] = "another"
            self.remote.files[f"requests/{tid}.json"] = encoded(req)
            if which in {"answered", "wrong-reply"}:
                reply = self.answer | {"task": tid}
                if which == "wrong-reply":
                    reply["challenge"] = "z" * 43
                self.remote.files[f"replies/{tid}.json"] = encoded(reply)
        result = inbox(self.repo)
        self.assertEqual(result["tasks"], [{k: self.req[k] for k in ("task", "stage", "expires_at")}])
        self.assertEqual(result["rejected"], 2)
        for private_value in (self.req["challenge"], self.req["prompt"], self.answer["text"]):
            self.assertNotIn(private_value, json.dumps(result, ensure_ascii=False))
        self.assertEqual(len(self.remote.writes), 2)

    def test_inbox_is_bounded_and_can_continue_while_rechecking_the_binding(self):
        for number in range(INBOX_PAGE + 3):
            tid = str(uuid.UUID(int=number + 1))
            self.remote.files[f"requests/{tid}.json"] = encoded(self.req | {"task": tid})
        first = inbox(self.repo)
        self.assertEqual(len(first["tasks"]), INBOX_PAGE)
        second = inbox(self.repo, first["next_after"])
        self.assertEqual(len(second["tasks"]), 3)
        self.assertIsNone(second["next_after"])
        self.assertTrue(first["tasks"][-1]["task"] < second["tasks"][0]["task"])
        self.remote.repo["private"] = False
        self.remote.gets.clear()
        with self.assertRaises(Refused):
            inbox(self.repo)
        self.assertNotIn("requests", self.remote.gets)

    def test_inbox_rejects_untrusted_directory_entries_and_oversized_listing(self):
        self.remote.directory_override = [
            {
                "name": self.tid + ".json",
                "path": "elsewhere/" + self.tid + ".json",
                "type": "file",
                "size": 20,
                "sha": "c" * 40,
            },
            {"name": "../secrets", "type": "symlink", "path": "requests/../secrets"},
        ]
        result = inbox(self.repo)
        self.assertEqual(result["tasks"], [])
        self.assertEqual(result["rejected"], 2)
        self.assertNotIn("requests/" + self.tid + ".json", self.remote.gets)
        self.remote.directory_override = [{"name": "a" * (100 * 1024)}]
        with self.assertRaises(Refused):
            inbox(self.repo)

    def test_authenticating_private_identity_and_member_before_writes(self):
        for field, bad in [
            ("id", 923),
            ("full_name", "owner/another"),
            ("private", False),
            ("visibility", "internal"),
            ("archived", True),
        ]:
            with (
                self.subTest(field=field),
                patch.dict(self.remote.repo, {field: bad}),
                self.assertRaises(Refused),
            ):
                self.tick()
        self.remote.files[MEMBER_FILE] = encoded({"v": 1, "actor": "other"})
        with self.assertRaises(Refused):
            self.tick()
        self.assertEqual(self.remote.writes, [("PUT", MEMBER_FILE)])

    def test_request_reply_round_trip_preserves_original_body_and_retries(self):
        self.remote.drop_put = True
        with self.assertRaises(RuntimeError):
            self.tick()
        self.assertEqual(self.tick()["waiting"], 1)
        cloud_file = self.root / "cloud-local-question.json"
        publish_once(cloud_file, fetch(self.repo, self.tid))
        self.remote.race = True
        respond(self.repo, cloud_file, self.answer["text"])
        respond(self.repo, cloud_file, self.answer["text"])
        self.assertEqual(self.tick()["received"], 1)
        self.assertEqual(load_message(self.mailbox / self.reply_name), self.answer)
        self.assertEqual(self.tick()["closed"], 1)
        self.assertEqual(self.tick()["closed"], 1)
        self.assertNotIn(self.request_name, self.remote.files)
        respond(
            self.repo, cloud_file, self.answer["text"]
        )  # Lost acknowledgments can be queried even after closure.
        self.assertEqual(self.remote.writes.count(("PUT", self.request_name)), 1)
        self.assertEqual(self.remote.writes.count(("PUT", self.reply_name)), 1)
        self.assertEqual(self.remote.writes.count(("DELETE", self.request_name)), 1)
        self.assertEqual(json.loads(self.remote.files[self.reply_name])["text"], self.answer["text"])

    def test_wrong_or_ambiguous_reply_never_reaches_member(self):
        self.tick()
        changes = [
            {"challenge": "b" * 43},
            {"actor": "other"},
            {"task": str(uuid.uuid4())},
            {"thread": str(uuid.uuid4())},
            {"text": " "},
            {"text": self.req["challenge"]},
            {"private_key": "anything"},
        ]
        invalid = [encoded(self.answer | diff) for diff in changes] + [
            encoded(self.answer).replace(b"{", b'{"v":999,', 1)
        ]
        for raw in invalid:
            self.remote.files[self.reply_name] = raw
            self.assertEqual(self.tick()["rejected"], 1)
            self.assertFalse((self.mailbox / self.reply_name).exists())

    def test_withdraw_after_lost_ack_and_late_reply(self):
        self.remote.drop_put = True
        with self.assertRaises(RuntimeError):
            self.tick()
        (self.mailbox / self.request_name).unlink()
        self.remote.files[self.reply_name] = encoded(self.answer)
        self.assertEqual(self.tick()["closed"], 1)
        self.assertNotIn(self.request_name, self.remote.files)
        self.assertFalse((self.mailbox / self.reply_name).exists())

    def test_tampered_record_never_overwritten_or_deleted(self):
        self.tick()
        self.remote.files[self.request_name] = encoded(self.req | {"prompt": "another task"})
        self.assertEqual(self.tick()["rejected"], 1)
        with self.assertRaises(Refused):
            respond(self.repo, self.mailbox / self.request_name, self.answer["text"])
        (self.mailbox / self.request_name).unlink()
        self.assertEqual(self.tick()["rejected"], 1)
        self.assertIn(self.request_name, self.remote.files)

    def test_expired_task_and_wrong_local_binding_are_not_published(self):
        expired = self.req | {"expires_at": "2000-01-01T00:00:00Z"}
        (self.mailbox / self.request_name).write_bytes(encoded(expired))
        self.assertEqual(self.tick()["rejected"], 1)
        self.assertNotIn(self.request_name, self.remote.files)
        (self.mailbox / MEMBER_FILE).write_bytes(encoded({"v": 1, "actor": "other"}))
        with self.assertRaises(Refused):
            self.tick()

    def test_redirects_refused_and_private_token_file_checked(self):
        redirect = NoRedirect()
        with self.assertRaises(ApiError):
            redirect.redirect_request(
                request.Request("https://api.github.com"), None, 301, "", {}, "https://elsewhere.invalid"
            )
        credentials = self.root / "token"
        credentials.write_text("synthetic")
        credentials.chmod(0o644)
        if os.name == "posix":
            with self.assertRaises(Refused):
                limited_text(credentials, 512, secret=True)
        credentials.chmod(0o600)
        self.assertEqual(
            Config("owner/guest-box", 12345, "guest", token_file=str(credentials)).token(), "synthetic"
        )

    def test_duplicate_conflicting_reply_is_never_overwritten(self):
        self.tick()
        respond(self.repo, self.mailbox / self.request_name, "第一条")
        with self.assertRaises(Refused):
            respond(self.repo, self.mailbox / self.request_name, "第二条")
        self.assertEqual(self.tick()["received"], 1)
        self.assertEqual(load_message(self.mailbox / self.reply_name)["text"], "第一条")
