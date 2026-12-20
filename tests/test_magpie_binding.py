import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from desk.magpie_binding import BindingUnavailable, candidate_for


class MagpieBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name).resolve() / "project"
        self.project.mkdir()
        folder = self.project.parent / "records"
        folder.mkdir()
        self.enterContext(patch.dict(os.environ, MAGPIE_CHAT_SESSION_DIR=str(folder)))
        name = hashlib.sha256(str(self.project).encode()).hexdigest()[:40] + ".json"
        self.file = folder / name
        self.active = dict(url="https://chatgpt.com/c/synthetic-thread", generation=2, taskId="fixture.completed")
        self.checkpoint = dict(taskId=self.active["taskId"], protocolState="DONE", waitingFor="none")
        self.native = str(uuid.uuid4())

    def save(self, **changes):
        data = dict(version=1, generation=2, active=self.active, checkpoint=self.checkpoint,
                    linkedRoot=str(self.project), nativeThreadId=self.native)
        data.update(changes)
        self.file.write_text(json.dumps(data), encoding="utf-8")

    def test_completed_binding_can_be_located_by_exact_root_or_explicit_record(self):
        self.save()
        self.assertEqual(candidate_for(self.project), self.native)
        self.save(launch=dict(taskId=self.active["taskId"], chatUrl=self.active["url"], status="acknowledged"))
        self.assertEqual(candidate_for(self.project, self.file), self.native)

    def test_nonfinal_mismatched_or_unknown_binding_refused(self):
        for change in (
            dict(version=2), dict(version=True), dict(generation=1), dict(generation=True),
            dict(pending={"requestId": "unused"}), dict(nativeThreadId="not-a-uuid"),
            dict(active=dict(self.active, url="https://example.com/c/synthetic-thread")),
            dict(checkpoint=dict(self.checkpoint, taskId="older.task")),
            dict(checkpoint=dict(self.checkpoint, protocolState="INIT")),
            dict(checkpoint=dict(self.checkpoint, waitingFor="operator")),
            dict(launch=dict(taskId=self.active["taskId"], chatUrl=self.active["url"], status="queued_unconfirmed")),
            dict(launch=dict(taskId="older.task", chatUrl=self.active["url"], status="acknowledged")),
        ):
            with self.subTest(fields=list(change)):
                self.save(**change)
                with self.assertRaises(BindingUnavailable):
                    candidate_for(self.project)

    def test_record_cannot_select_another_project_or_redirect_to_a_different_file(self):
        self.save()
        other = self.project.parent / "another-project"
        other.mkdir()
        with self.assertRaises(BindingUnavailable):
            candidate_for(other, self.file)
        renamed = self.file.with_name("unrelated.json")
        self.file.rename(renamed)
        with self.assertRaises(BindingUnavailable):
            candidate_for(self.project)
        with self.assertRaises(BindingUnavailable):
            candidate_for(self.project, renamed)
        try:
            self.file.symlink_to(renamed)
        except OSError:
            self.skipTest("Local account cannot create symlinks")
        with self.assertRaises(BindingUnavailable):
            candidate_for(self.project)

    def test_unreadable_or_oversized_input_has_a_redacted_error(self):
        for raw in (b"private-invalid-content", b"P" * 48001):
            self.file.write_bytes(raw)
            with self.assertRaises(BindingUnavailable) as error:
                candidate_for(self.project)
            self.assertNotIn("private", str(error.exception))
            self.assertNotIn(str(self.project), str(error.exception))
