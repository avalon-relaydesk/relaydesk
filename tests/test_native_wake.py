from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from desk import codex_reader, native_wake as wake


def uid():
    return str(uuid.uuid4())


class LocalResponses(BaseHTTPRequestHandler):
    """A local static Responses fixture. No real provider, model or account is used."""
    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        self.server.requests.append(raw)
        message = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": "Fixture receipt.", "annotations": []}]}
        resp = {"id": "resp_fixture", "model": "relayfixture", "object": "response",
                "status": "completed", "output": [message]}
        events = [{"type": "response.created", "response": dict(resp, status="in_progress", output=[])},
                  {"type": "response.output_item.done", "output_index": 0, "item": message},
                  {"type": "response.completed", "response": resp}]
        body = "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def fixture_chat(root):
    """A real, loaded Codex thread with a user turn in an isolated local profile."""
    root = Path(root)
    project, home = root / "project", root / "codex"
    project.mkdir()
    home.mkdir(mode=0o700)
    control = home / "app-server-control"
    control.mkdir(mode=0o700)
    sock = control / "app-server-control.sock"
    with ExitStack() as stack:
        http = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), LocalResponses))
        http.requests = []
        pump = threading.Thread(target=http.serve_forever, daemon=True)
        pump.start()
        stack.callback(pump.join)
        stack.callback(http.shutdown)
        (home / "config.toml").write_text(
            'model = "relayfixture"\nmodel_provider = "relayfixture"\n'
            '[model_providers.relayfixture]\nname="fixture"\n'
            f'base_url="http://127.0.0.1:{http.server_port}/v1"\n'
            'wire_api="responses"\nrequires_openai_auth=false\n', encoding="utf-8")
        # No inherited account, configured project or credentials in the test host.
        env = {"PATH": os.environ["PATH"], "HOME": str(root), "CODEX_HOME": str(home),
               "LANG": "C.UTF-8", "NO_PROXY": "127.0.0.1,localhost"}
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        proc = subprocess.Popen(["codex", "app-server", "--listen", "unix://" + str(sock)],
                                cwd=project, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        stack.callback(proc.wait, 4)
        stack.callback(proc.terminate)
        end = time.monotonic() + 5
        while not sock.exists() and proc.poll() is None and time.monotonic() < end:
            time.sleep(.05)
        rpc = stack.enter_context(wake.daemon_channel())
        native = rpc("thread/start", {"cwd": str(project), "modelProvider": "relayfixture",
                                      "model": "relayfixture", "ephemeral": False, "sandbox": "read-only",
                                      "approvalPolicy": "never"})
        session = native["result"]["thread"]["id"]
        item = {"type": "text", "text": "Isolated queue test.", "text_elements": []}
        first = rpc("turn/start", {"threadId": session, "input": [item]})["result"]["turn"]["id"]

        def completed():
            response = rpc("thread/read", {"threadId": session, "includeTurns": True})
            if "error" in response and any(s in response["error"].get("message", "") for s in
                                           ("no rollout found", "before first user message", "not materialized")):
                return set()
            if "result" not in response:
                raise AssertionError(response.get("error"))
            rows = response["result"]["thread"]["turns"]
            return {r["id"] for r in rows if r["status"] == "completed"}

        until = time.monotonic() + 15
        while first not in completed() and time.monotonic() < until:
            time.sleep(.1)
        if first not in completed() or not http.requests:
            raise AssertionError("isolated fixture provider did not complete the original test turn")
        yield project, session, rpc, completed


class NativeWakeTests(unittest.TestCase):
    def test_invalid_identifiers_never_invoke_codex(self):
        with patch.object(codex_reader, "_rpc") as rpc:
            for unexpected in (dict(event_id="q; command"), dict(actor="a\ncommand"), dict(post="")):
                args = dict(cwd=Path.cwd(), session=uid(), event_id=uid(), kind="mailbox", actor="codex-peer", post=uid())
                self.assertEqual(wake.dispatch(**(args | unexpected)), "unverified")
            rpc.assert_not_called()

    def test_metadata_must_match_live_unarchived_project(self):
        session = uid()
        thread = {"id": session, "ephemeral": False, "cwd": str(Path.cwd())}
        with patch.object(codex_reader, "_rpc", side_effect=[
                {"result": {"thread": thread}}, {"result": {"data": [], "nextCursor": None}}]):
            self.assertFalse(wake.prepare(Path.cwd(), session))
        with patch.object(codex_reader, "_rpc", return_value={"result": {"thread": thread}}) as rpc:
            self.assertFalse(wake.prepare(Path.cwd().parent, session))
            rpc.assert_called_once()

    def test_uncertain_add_and_active_host(self):
        event, session = uid(), uid()
        def simulate(method, params):
            if method == "thread/read":
                return {"result": {"thread": {"id": session, "ephemeral": False, "cwd": str(Path.cwd()),
                                              "status": {"type": "active"}}}}
            self.assertEqual(method, "thread/queue/add")
            if lost:
                raise codex_reader.CodexOutcomeUnknown()
            return {"result": {"queuedSubmission": {"clientUserMessageId": event, "id": uid(),
                                                   "input": params["input"]}}}

        for lost, expected in ((False, "queued"), (True, "unknown")):
            self.assertEqual(wake.owner_queue(simulate, Path.cwd(), session, event, "local marker"), expected)

    def test_no_second_add_when_proxy_disconnects_during_submission(self):
        event, session, post = uid(), uid(), uid()
        def call(method, params):
            if method == "thread/read":
                return {"result": {"thread": {"id": session, "cwd": str(Path.cwd()), "ephemeral": False,
                                               "status": {"type": "idle"}}}}
            self.assertEqual((method, params["clientUserMessageId"]), ("thread/queue/add", event))
            if disconnected_mid_add:
                raise BrokenPipeError()
            return {"result": {"queuedSubmission": None}}

        @contextmanager
        def disconnected():
            yield call

        with patch.object(wake, "prepare", return_value=True), patch.object(wake, "queued_submission", return_value=None), \
                patch.object(wake, "daemon_channel", disconnected), patch.object(subprocess, "run") as fallback:
            for disconnected_mid_add in (True, False):
                self.assertEqual(wake.dispatch(Path.cwd(), session, event, kind="mailbox", post=post, actor="test"),
                                 "unknown")
            fallback.assert_not_called()

    @unittest.skipUnless(os.name == "posix" and shutil.which("codex") and os.getenv("RELAY_NATIVE_WAKE_LIVE") == "1",
                         "requires opt-in and local Codex with a private test socket")
    def test_real_durable_queue_and_owner_turn(self):
        with tempfile.TemporaryDirectory() as tmp, fixture_chat(tmp) as (project, session, rpc, completed):
            post, event = uid(), uid()
            args = dict(cwd=project, session=session, event_id=event, post=post, actor="backend",
                        kind="handoff", sender="codex-peer")
            initial = completed()
            control = Path(os.environ["CODEX_HOME"]) / "app-server-control/app-server-control.sock"
            detached = control.with_name("test-detached.sock")
            control.rename(detached)
            try:
                self.assertEqual(wake.dispatch(**args), "queued")
                self.assertEqual(wake.dispatch(**args), "queued")
                queue = rpc("thread/queue/list", {"threadId": session})["result"]["data"]
                self.assertEqual(len(queue), 1)
                self.assertIn(event, queue[0]["input"][0]["text"])
            finally:
                detached.rename(control)
            # Reconnecting to the owning host may start the already queued entry;
            # it cannot add the same message again under a different native ID.
            self.assertIn(wake.dispatch(**args), {"started", "queued"})
            until = time.monotonic() + 12
            while not completed() - initial and time.monotonic() < until:
                time.sleep(.1)
            self.assertEqual(len(completed() - initial), 1)
            initial = completed()
            second_event = uid()
            # The Windows receiver speaks WebSocket over an installed CLI proxy's
            # raw pipes. Exercise that byte transport against this loaded test host.
            channel = wake.daemon_channel
            with patch.object(wake, "daemon_channel", lambda: channel(use_proxy=True)), \
                    patch.object(subprocess, "run", side_effect=AssertionError("unexpected queue CLI fallback")):
                # This host can also consume the head between queue/add and queue/list.
                self.assertIn(wake.dispatch(**(args | {"event_id": second_event})), {"started", "queued"})
            until = time.monotonic() + 12
            while not completed() - initial and time.monotonic() < until:
                time.sleep(.1)
            self.assertEqual(len(completed() - initial), 1)
            turns = rpc("thread/read", {"threadId": session, "includeTurns": True})["result"]["thread"]["turns"]
            turn = next(t for t in turns if t["id"] in completed() - initial)
            self.assertTrue(any(second_event in i["text"] for m in turn["items"] if m["type"] == "userMessage"
                                for i in m["content"] if i["type"] == "text"))


if __name__ == "__main__":
    unittest.main()
