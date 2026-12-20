"""Offline checks for the owner's paid diagnostic boundary and statistical evidence."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from desk import fingerprint_cases as cases, gateway_bridge as bridge, gateway_fingerprint as fp
from desk.store import Fault


PROTOCOLS = ("chat", "responses", "messages", "gemini")
EPOCH = "f" * 32
KEY = "synthetic-owner-key-for-tests"
MODEL = "test-v1"
NODE = {"alias": "test", "index": 1, "model": MODEL, "name": "Local", "protocols": list(PROTOCOLS),
        "input_rate": 1, "output_rate": 2}


def answer(proto, case, text=None):
    code = case.answer
    text = text if text is not None else (json.dumps({"code": code}) if case.kind == "structure" else code)
    tool = {"name": "report_code", "arguments": json.dumps({"code": code})}
    if case.kind == "stream":
        frames = {
            "chat": [{"choices": [{"delta": {"content": code}}], "model": MODEL}, "[DONE]"],
            "responses": [{"type": "response.output_text.delta", "delta": code},
                          {"type": "response.completed", "response": {"model": MODEL}}],
            "messages": [{"type": "message_start", "message": {"model": MODEL}},
                         {"type": "content_block_delta", "delta": {"type": "text_delta", "text": code}},
                         {"type": "message_stop"}],
            "gemini": [{"modelVersion": MODEL, "candidates": [
                {"content": {"parts": [{"text": code}]}, "finishReason": "STOP"}]}],
        }[proto]
        return "".join("data: " + (v if isinstance(v, str) else json.dumps(v)) + "\r\n\r\n" for v in frames).encode()
    is_call = case.kind == "tool"
    if proto == "chat":
        msg = {"tool_calls": [{"function": tool}]} if is_call else {"content": text}
        return {"model": MODEL, "choices": [{"message": msg}]}
    if proto == "responses":
        out = ({"type": "function_call", **tool} if is_call else
               {"type": "message", "content": [{"type": "output_text", "text": text}]})
        return {"model": MODEL, "output": [out]}
    if proto == "messages":
        part = ({"type": "tool_use", "name": "report_code", "input": {"code": code}}
                if is_call else {"type": "text", "text": text})
        return {"model": MODEL, "content": [part]}
    part = {"functionCall": {"name": "report_code", "args": {"code": code}}} if is_call else {"text": text}
    return {"modelVersion": MODEL, "candidates": [{"content": {"parts": [part]}}]}


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        (self.state / "model-profiles").mkdir()
        self.server = SimpleNamespace(state=self.state, worker_only=False, model_gateway_host="127.0.0.1",
            model_gateway_port=55111, model_gateway_key=KEY,
            store=SimpleNamespace(owner_id="owner", check_access=lambda actor: None))
        self.enterContext(patch.object(bridge, "_gateway_request", return_value={"epoch": EPOCH, "nodes": [NODE]}))
        self.runinfo, self.gateway = fp._runtime(self.server, {})
        self.params = dict(alias="test", index=1, protocol="chat", suite="quick", effort="default",
                           baseline="", revision=self.runinfo["revision"], epoch=EPOCH, confirm=True)
        self.addCleanup(fp._JOBS.pop, self.state, None)

    def test_owner_confirm_revision_node_and_fixed_suites(self):
        for path in ("", "/progress", "/start", "/cancel"):
            with self.assertRaises(Fault) as error:
                bridge.handle(self.server, "agent", "POST", fp._ROOT + path, self.params)
            self.assertEqual(error.exception.status, 403)
        with patch.object(bridge, "_gateway_request_raw") as http:
            for edits in [dict(confirm=False), dict(confirm=1), dict(epoch="old"), dict(revision="old"),
                          dict(prompt="custom"), dict(protocol="foreign"), dict(alias="auto/test"),
                          dict(index=True), dict(index=2), dict(suite=["quick"]), dict(effort="x"),
                          dict(suite="deep", effort="low"), dict(baseline="does-not-exist")]:
                with self.subTest(edits=edits), self.assertRaises(Fault):
                    fp.handle(self.server, "POST", fp._ROOT + "/start", self.params | edits, {})
            self.server.gateway_pending_reload = True
            with self.assertRaises(Fault):
                fp.handle(self.server, "POST", fp._ROOT + "/start", self.params, {})
            http.assert_not_called()
        self.assertNotIn(KEY, json.dumps(self.runinfo))
        self.assertNotIn("input_rate", json.dumps(self.runinfo))
        self.server.gateway_pending_reload = False
        self.server.model_gateway_host = "example.com"
        with patch.object(bridge, "_gateway_request") as get:
            self.assertFalse(fp.handle(self.server, "GET", fp._ROOT, {}, {})["ready"])
            get.assert_not_called()

    def test_start_single_job_cancel_and_thread_error(self):
        def handle(path, data):
            return fp.handle(self.server, "POST", fp._ROOT + path, data, {})
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("test")):
            with self.assertRaises(Fault):
                handle("/start", self.params)
            self.assertIsNone(fp._status(self.state)["job"])
        with patch.object(threading.Thread, "start"):
            job = handle("/start", self.params)
            self.assertNotIn("cells", job)
            with self.assertRaises(Fault):
                handle("/start", self.params)
            with self.assertRaises(Fault):
                handle("/cancel", {"id": "wrong"})
            handle("/cancel", {"id": job["id"]})
            report, cancel = fp._JOBS[self.state]
            self.assertTrue(cancel.is_set())
            self.assertTrue(fp._status(self.state)["job"]["cancelling"])
            with patch.object(bridge, "_gateway_request_raw") as request:
                fp._run(self.server, self.gateway, self.params["revision"], EPOCH, report, cancel, None)
                request.assert_not_called()
            self.assertEqual(fp._status(self.state)["history"][0]["state"], "cancelled")

    def test_all_protocols_text_sse_tool_history_and_limits(self):
        for proto in PROTOCOLS:
            for suite, total in cases.LIMITS.items():
                effort = "none" if suite == "deep" else "high"
                info = cases.suite_info(suite, NODE, proto, effort)
                self.assertEqual(info["requests"], total)
                self.assertGreater(info["cost"], 0)
                self.assertEqual(info["output_limit"], total * (16 if suite == "deep" else 512))
                items = list(cases.cases(suite, "SYNTHETIC"))
                self.assertEqual(len(items), total)
                for case in items:
                    path, body = cases.payload(case, "test", proto, effort)
                    self.assertTrue(path.startswith("/v1"))
                    self.assertNotIn(KEY, json.dumps(body))
                    self.assertIn(json.dumps(case.prompt, ensure_ascii=False), json.dumps(body, ensure_ascii=False))
                    if case.history:
                        self.assertIn(case.history, json.dumps(body))
                    if case.options:
                        self.assertEqual(body.get("generationConfig", body)["temperature"], 1)
                        self.assertEqual(cases.grade(case, proto, answer(proto, case, case.options[1])), 1)
                        self.assertIsNone(cases.grade(case, proto, answer(proto, case, "unlisted")))
                    else:
                        raw = answer(proto, case)
                        self.assertIs(cases.grade(case, proto, raw), True, (proto, case.kind))
                        if case.kind == "stream":
                            self.assertIsNone(cases.grade(case, proto, b'data: {"incomplete":true}\n\n'))
                        elif case.kind == "tool":
                            self.assertFalse(cases.grade(case, proto, answer(proto, cases.Case("tool", "", "wrong"))))
                        else:
                            self.assertFalse(cases.grade(case, proto, answer(proto, case, "wrong")))
                    self.assertIsNone(cases.grade(case, proto, {"error": "synthetic"}))
        self.assertIsNone(cases.suite_info("quick", {"alias": "test"}, "chat", "default")["cost"])

    def run_suite(self, suite, *, baseline="", proto="chat", effect=None):
        params = self.params | dict(suite=suite, baseline=baseline, protocol=proto)
        report, ref = fp._validate(params, self.runinfo, fp._history(self.state))
        cancel = threading.Event()
        items = iter(cases.cases(suite, "AXA1B2C3D4"))
        requests = []

        def fake(port, key, method, path, *, payload, timeout, host, extra_headers, expect_sse):
            self.assertEqual((host, port, key, method), ("127.0.0.1", 55111, KEY, "POST"))
            self.assertEqual(extra_headers["X-Avalon-Probe"], EPOCH + ".1")
            case = next(items)
            self.assertEqual((path, payload), cases.payload(case, "test", proto, report["effort"]))
            self.assertEqual(expect_sse, case.kind == "stream")
            requests.append(case.kind)
            obj = answer(proto, case, case.options[0] if case.options else None)
            if effect:
                obj = effect(case, obj, cancel)
            return 200, {}, obj

        with patch.object(bridge, "_gateway_request_raw", side_effect=fake), patch.object(cancel, "wait"), \
                patch.object(fp.secrets, "token_hex", return_value="a1b2c3d4"):
            fp._run(self.server, self.gateway, params["revision"], EPOCH, report, cancel, ref)
        self.assertEqual(report["sent"], len(requests))
        return report

    def test_paired_quick_and_ability_metadata_and_no_raw_data(self):
        quick = self.run_suite("quick")
        self.assertEqual(quick["passed"], 8)
        again = self.run_suite("quick", baseline=quick["id"], effect=lambda case, obj, _:
            dict(obj, model="other-provider-model") if isinstance(obj, dict) else obj)
        self.assertEqual(again["comparison"]["delta"], 0)
        self.assertEqual(again["reported"], 8)
        self.assertEqual(again["mismatched"], 7)
        self.assertEqual(again["checks"]["stream"]["reference_passed"], 1)
        ability = self.run_suite("ability", proto="messages")
        self.assertEqual(ability["passed"], 24)
        self.assertEqual(len(ability["checks"]), 6)
        raw = fp._file(self.state).read_text()
        for private in ("AXA1B2C3D4", "MARKER=", "other-provider-model", "report_code", KEY, EPOCH):
            self.assertNotIn(private, raw)
        for key, value in [("version", -1), ("protocol", "messages"), ("effort", "medium"),
                           ("model", "test-v2"), ("suite", "ability"), ("state", "cancelled")]:
            with self.subTest(key=key), self.assertRaises(Fault):
                fp._validate(self.params | {"baseline": quick["id"]}, self.runinfo, [quick | {key: value}])

    def test_deep_advisory_drift_reproducible_missing_and_invalid(self):
        first = self.run_suite("deep")
        self.assertEqual(first["state"], "complete")
        self.assertEqual(first["valid"], 120)
        self.assertEqual(first["comparison"]["verdict"], "unpaired")
        self.assertEqual(first["effort"], "none")
        self.assertEqual(cases.compare(first["cells"], first["cells"]),
                         {"jsd": 0, "p": 1, "verdict": "no_signal"})
        changed = self.run_suite("deep", baseline=first["id"],
            effect=lambda c, obj, _: answer("chat", c, c.options[1]))
        self.assertEqual(changed["checks"]["number_en"]["jsd"], 1)
        self.assertEqual(changed["checks"]["letter_zh"]["reference_valid"], 15)
        self.assertEqual(changed["comparison"], {"jsd": 1, "p": 0.001, "verdict": "drift"})
        missing = self.run_suite("deep", baseline=first["id"], effect=lambda c, obj, _:
            answer("chat", c, "not an option") if c.kind == "animal_en" else obj)
        self.assertEqual(missing["state"], "insufficient")
        self.assertLess(missing["sent"], 120)
        self.assertIn("invalid_samples", missing["issues"])
        self.assertEqual(missing["checks"]["animal_en"]["samples"], 6)
        self.assertEqual(cases.compare(missing["cells"], first["cells"]), {"verdict": "insufficient"})
        self.assertNotIn("cells", json.dumps(fp._status(self.state)))

    def test_invalid_stream_thinking_unsupported_or_rate_limit_never_infer_drift(self):
        for code in (400, 422, 429, 503, 409):
            def error(*args):
                raise bridge._GatewayHTTPError(code, "test", body="do-not-retain")
            report = self.run_suite("deep", effect=error)
            self.assertEqual(report["sent"], 1)
            self.assertIn(report["state"], ("failed", "changed", "insufficient"))
            self.assertNotIn("do-not-retain", fp._file(self.state).read_text())
        report = self.run_suite("deep", effect=lambda c, obj, _: dict(obj, usage={"thinking_tokens": 3}))
        self.assertEqual(report["sent"], 1)
        self.assertEqual(report["state"], "insufficient")
        report = self.run_suite("quick", effect=lambda c, obj, _: b"" if c.kind == "stream" else obj)
        self.assertEqual(report["state"], "insufficient")
        self.assertEqual(report["valid"], 7)

    def test_mid_run_cancel_reload_and_report_retention(self):
        def stop(case, obj, cancel):
            cancel.set()
            return obj
        for _ in range(fp._KEEP + 1):
            report = self.run_suite("ability", effect=stop)
            self.assertEqual(report["sent"], 1)
            self.assertEqual(report["state"], "cancelled")
        self.assertEqual(len(fp._history(self.state)), fp._KEEP)

        def changed(case, obj, cancel):
            (self.state / "model-profiles" / "gateway.env").write_text("CHANGED=true\n", encoding="utf8")
            return obj
        report = self.run_suite("deep", effect=changed)
        self.assertEqual(report["sent"], 1)
        self.assertEqual(report["state"], "changed")

    def test_do_not_replace_corrupt_history_or_spend_before_validation(self):
        filename = fp._file(self.state)
        filename.write_text("bad history", encoding="utf8")
        with patch.object(bridge, "_gateway_request_raw") as http, self.assertRaises(Fault):
            fp.handle(self.server, "POST", fp._ROOT + "/start", self.params, {})
        http.assert_not_called()
        self.assertEqual(filename.read_text(), "bad history")

    def test_native_probes_through_handler_and_privacy_for_each_protocol(self):
        from desk.model_gateway import Gateway
        from tests.test_gateway_keys_and_compat import FakeResponse, _exchange
        config = {
            "plugins": [{"type":"privacy_guard", "mode":"mask"}],
            "models": {"family/model": {"base_url":"https://provider.invalid/v1", "model":MODEL,
                                        "api_key_env":"UPSTREAM", "protocols":list(PROTOCOLS)}}}
        env = {"RELAYDESK_MODEL_KEY":KEY, "UPSTREAM":"test-fixture-private-key"}
        with Gateway(config, env) as gw:
            for proto in PROTOCOLS:
                for case in cases.cases("quick", "AX000ABCDE"):
                    path, payload = cases.payload(case, "family/model", proto, "high")
                    wire = json.dumps(payload).encode()
                    output = answer(proto, case)
                    def opened(req, timeout):
                        self.assertIsNone(req.get_header("X-avalon-probe"))
                        sent = json.loads(req.data)
                        if proto == "gemini":
                            self.assertIn("/models/" + MODEL + ":", req.full_url)
                            self.assertEqual(sent, payload)
                        else:
                            self.assertEqual(sent, payload | {"model": MODEL})
                        if case.kind == "stream":
                            return FakeResponse(output, "text/event-stream")
                        return FakeResponse(json.dumps(output).encode())
                    with self.subTest(protocol=proto, case=case.kind):
                        status, _, raw = _exchange(gw, "POST", path, wire, {
                            "Authorization":"Bearer " + KEY, "X-Avalon-Probe":gw.probe_epoch + ".0",
                            "Content-Type":"application/json", "Content-Length":str(len(wire))}, opener_fn=opened)
                        self.assertEqual(status, 200, raw)
                        value = raw if case.kind == "stream" else json.loads(raw)
                        self.assertIs(cases.grade(case, proto, value), True)
                        q = gw.usage_ledger.recent(limit=1)[0]["quality"]
                        self.assertEqual(q["loss"], [])
                        self.assertEqual(q["reported"], MODEL)
                        self.assertTrue(q["probe"])
                        if case.kind == "stream":
                            self.assertTrue(q["stream_complete"])
                        self.assertEqual(q["state"], "observed")
            self.assertEqual(gw.usage_ledger.summary()["total_requests"], 32)

    def test_corrupt_saved_distribution_refused_before_spending(self):
        prior = self.run_suite("deep")
        prior["cells"]["animal_en"][1] = 12345
        prior_text = json.dumps([prior])
        fp._file(self.state).write_text(prior_text, encoding="utf8")
        with patch.object(bridge, "_gateway_request_raw") as http, self.assertRaises(Fault):
            fp.handle(self.server, "POST", fp._ROOT + "/start",
                      self.params | dict(suite="deep", baseline=prior["id"]), {})
        http.assert_not_called()
        self.assertEqual(fp._file(self.state).read_text(), prior_text)
