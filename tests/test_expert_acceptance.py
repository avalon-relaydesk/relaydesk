import json
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from desk.store import Store
from probes.expert_acceptance import decode_result, dispatch, receive, verify


def output(reply, extra=()):
    rows = [{"type": "system", "subtype": "init"}, *extra,
            {"type": "result", "exit_code": 0, "session_id": "private-session", "text": json.dumps(reply)}]
    return CompletedProcess(["hermes"], 0, "\n".join(json.dumps(r) for r in rows), "")


class StoreClient:
    def __init__(self, store, actor):
        self.store, self.actor = store, actor

    def call(self, route, data=None):
        return self.store.handle(self.actor, "POST" if data is not None else "GET", route, data)


class ExpertTests(unittest.TestCase):
    def test_invalid_and_incomplete_output_never_passes(self):
        expected = {"name": "relay-sample", "version": "0.1.0", "task": "public-id"}
        wrong = decode_result(output(dict(expected, task="other")), expected)
        self.assertEqual(wrong["status"], "failed")
        with_tool = decode_result(output(expected, [{"type": "tool_use", "input": "private args"}]), expected)
        self.assertEqual(with_tool["status"], "failed")
        incomplete = decode_result(CompletedProcess(["hermes"], 1, "{}", "private diagnostic"), expected)
        self.assertEqual(incomplete["status"], "decision")
        self.assertNotIn("private", str([wrong, with_tool, incomplete]))
        good = decode_result(output(expected), expected)
        self.assertEqual(good["status"], "succeeded")
        self.assertNotIn("private-session", str(good))

    def test_receipt_author_and_repeated_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            store = Store(state / "central.sqlite", {"owner": {"role": "user", "scopes": ["demo"]},
                                                      "expert": {"role": "agent", "scopes": ["demo"]}})
            owner, expert = StoreClient(store, "owner"), StoreClient(store, "expert")
            ids = dispatch(owner, "run")
            self.assertEqual(dispatch(owner, "run"), ids)
            thread, task = ids["thread"], ids["task"]
            expected = {"name": "relay-sample", "version": "0.1.0", "task": task}
            with patch("probes.expert_acceptance.subprocess.run", return_value=output(expected)) as native:
                receive(expert, state, thread, task)
                receive(expert, state, thread, task)
                native.assert_called_once()
                call = native.call_args
                self.assertIn(task, call.kwargs["input"])
                self.assertNotIn(task, call.args[0])
            report = verify(owner, thread, task)
            self.assertTrue(report["verified"])
            self.assertEqual(report["authors"], ["owner", "expert", "expert", "expert"])
