"""Exercise real handlers against synthetic clients, in-memory accounting and offline providers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from desk import gateway_bridge as bridge
from desk.model_gateway import Gateway, Handler, _GatewayReloader
from desk.model_gateway_protocol import StreamUsageTracker
from desk.route_groups import DECISION_LIMIT, public_decisions
from desk.store import Fault
from tests.test_gateway_keys_and_compat import FakeResponse, _exchange


GROUP = "group/studio"
MASTER = "synthetic-owner-key-for-decisions"
PROVIDER = "synthetic-upstream-key-for-decisions"
ENV = {"RELAYDESK_MODEL_KEY": MASTER, "PROVIDER_KEY": PROVIDER}
CHAT = "/v1/chat/completions"
STREAM = b'data: {"usage":{"prompt_tokens":5,"completion_tokens":3}}\n\ndata: [DONE]\n\n'


def route(model, protocol="chat", **extra):
    return {"base_url": "https://provider.example.invalid/v1", "model": model, "api_key_env": "PROVIDER_KEY",
            "name": "private-node", "protocols": [protocol], **extra}


def answer(*args, **kwargs):
    return FakeResponse(b'{"choices":[{"message":{"role":"assistant","content":"private-answer"}}],'
                        b'"usage":{"prompt_tokens":7,"completion_tokens":4}}')


def disconnect_body():
    """Simulate a client lost after receiving HTTP headers, not a provider read error."""
    headers_for = Handler.headers_for

    def send_headers(handler, *args, **kwargs):
        headers_for(handler, *args, **kwargs)
        handler.wfile.write = Mock(side_effect=BrokenPipeError("private-disconnect"))

    return patch.object(Handler, "headers_for", send_headers)


class DecisionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.keys = Path(tmp.name) / "keys.json"
        self.open = self.enterContext(patch("desk.model_gateway.request.build_opener")).return_value.open
        self.open.side_effect = answer

    def configure(self, members=None, strategy="order", paused=False, **options):
        models = members or {"a": route("private-model-a"), "b": route("private-model-b")}
        self.config = {"models": models, "route_groups": {
            GROUP: {"members": list(models), "strategy": strategy, "paused": paused}}, **options}
        self.gw = self.enterContext(Gateway(self.config, ENV, keys_path=self.keys))

    def key(self, *aliases, **limits):
        return self.gw.key_store.create_key("private-label", "private-agent",
                                            allowed_aliases=list(aliases), **limits)[1]

    def send(self, *, path=CHAT, alias=GROUP, key=MASTER, stream=False, status=200):
        body = json.dumps({"model": alias, "stream": stream, "max_tokens": 64, "messages": [
            {"role": "user", "content": "private-message"}]}).encode()
        headers = {"Authorization": "Bearer " + key, "X-Avalon-Agent": "private-agent",
                   "X-Avalon-Session": "private-session", "Content-Type": "application/json",
                   "Content-Length": str(len(body))}
        code, _, data = _exchange(self.gw, "POST", path, body, headers)
        self.assertEqual(code, status, data)
        return data

    def rows(self):
        return self.gw.status_snapshot()["group_decisions"]

    def test_one_completed_request_matches_actual_usage_and_never_exposes_client_or_provider(self):
        self.configure()
        key = self.key(GROUP, "b")
        for path in ("/v1/models", "/v1beta/models", "/v1/gateway/status"):
            code, _, _ = _exchange(self.gw, "GET", path, headers={"Authorization": "Bearer " + key})
            self.assertEqual(code, 403 if path.endswith("/status") else 200)
        self.gw.prepare("chat", {"model": GROUP, "messages": []}, {})
        self.send(alias="b", key=key)
        self.send(key="unknown", status=401)
        self.assertEqual(self.rows(), [])
        self.send(key=key)
        data = _exchange(self.gw, "GET", "/v1/gateway/status", headers={"Authorization": "Bearer " + MASTER})[2]
        row, = json.loads(data)["group_decisions"]
        self.assertEqual(row["reasons"], ["denied", "selected"])
        self.assertEqual((row["result"], row["status"], row["attempts"]), ("success", 200, 1))
        record = self.gw.usage_report()["recent"][0]
        self.assertEqual((record["alias"], row["usage_owner"], row["usage_id"]), ("b", "member", record["id"]))
        self.assertEqual((row["prompt_tokens"], row["completion_tokens"]), (7, 4))
        for private in (key, MASTER, PROVIDER, "private-", "example.invalid"):
            self.assertNotIn(private, json.dumps(row))

    def test_scoped_rotation_budget_and_native_preference(self):
        self.configure({"a": route("one"), "b": route("two", "messages"), "c": route("three")}, "rotate")
        key = self.key(GROUP, "a", "b", "c", rpm_limit=1)
        self.send()
        self.send(key=key)
        self.send(key=key, status=429)
        self.send()
        second, denied, scoped, first = self.rows()
        self.assertEqual(first["reasons"], ["selected", "native_first", "rotate"])
        self.assertEqual(second["reasons"], ["rotate", "native_first", "selected"])
        self.assertEqual((first["position"], scoped["position"], second["position"]), (1, 1, 2))
        self.assertEqual((denied["result"], denied["attempts"], denied["position"]), ("budget", 0, 0))
        self.assertEqual((denied["usage_owner"], denied["usage_status"]), ("group", 429))
        self.assertEqual(self.open.call_count, 3)

    def test_early_stops_pause_and_redirect_do_not_fabricate_upstream_attempts(self):
        self.configure(paused=True)
        self.send(status=503)
        self.assertEqual(self.rows()[0]["result"], "paused")
        self.configure({"a": route("one", paused=True), "b": route("two", rules=[{"to": "x"}]),
                        "c": route("three"), "d": route("four")},
                       routing_rules=[{"alias": "c", "action": "pause"}],
                       plugins=[{"type": "model_rewrite", "rules": [{"match": "d", "to": "a"}]}])
        self.send(status=503)
        self.send(key=self.key(GROUP), status=403)
        denied, blocked = self.rows()
        self.assertEqual(denied["result"], "denied")
        self.assertEqual(blocked["result"], "no_member")
        self.assertEqual(blocked["reasons"], ["paused", "rule_redirect", "rule_pause", "rewrite"])
        self.configure()
        self.send(path="/v1/messages/count_tokens", status=422)
        row, = self.rows()
        self.assertEqual(row["reasons"], ["native_required", "native_required"])
        self.assertEqual((row["result"], row["attempts"], row["native"]), ("native_required", 0, ""))
        self.open.assert_not_called()

    def test_retry_stays_in_pool_and_final_failure_is_recorded_once(self):
        self.configure({"a": {"upstreams": [route("primary"), route("secondary")]}, "b": route("backup")})
        def failure():
            return HTTPError("https://example.invalid", 503, "private-error", {}, None)

        self.open.side_effect = [failure(), answer(), failure(), failure()]
        self.send()
        self.send(status=503)
        failed, recovered = self.rows()
        self.assertEqual((failed["result"], failed["usage_status"]), ("upstream", 503))
        self.assertEqual(recovered["result"], "success")
        self.assertEqual(len(self.gw.usage_report()["recent"]), 2)
        for row in (failed, recovered):
            self.assertEqual((row["attempts"], row["reasons"]), (2, ["selected", "order"]))
            self.assertNotIn("private-error", json.dumps(row))

    def test_live_stream_only_appears_at_completion_and_provider_reset_has_partial_usage(self):
        self.configure()
        entered, release = threading.Event(), threading.Event()

        class Interrupted(FakeResponse):
            def read1(self, size):
                if self.tell():
                    entered.set()
                    if not release.wait(4):
                        raise AssertionError("stream stalled")
                    raise ConnectionResetError("private-disconnect")
                return super().read1(size)

        self.open.side_effect = [Interrupted(STREAM, "text/event-stream"), FakeResponse(STREAM, "text/event-stream")]
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(self.send, stream=True)
            try:
                self.assertTrue(entered.wait(4))
                self.assertEqual(self.rows(), [])
            finally:
                release.set()
            response.result()
        self.send(stream=True)
        success, interrupted = self.rows()
        self.assertEqual((success["stream"], success["status"], success["result"]), (True, 200, "success"))
        self.assertEqual((interrupted["status"], interrupted["result"]), (502, "stream"))
        self.assertEqual((interrupted["prompt_tokens"], interrupted["completion_tokens"]), (5, 3))
        self.assertEqual([row["status"] for row in self.gw.usage_report()["recent"]], [200, 502])

    def test_reset_during_open_or_nonstream_read_is_upstream_failure_and_can_retry(self):
        self.configure()
        reset = FakeResponse(b"")
        reset.read = Mock(side_effect=ConnectionResetError())
        self.open.side_effect = [ConnectionResetError(), reset]
        self.send(stream=True, status=502)
        self.send(status=502)
        self.assertEqual([(row["result"], row["status"]) for row in self.rows()], [("upstream", 502)] * 2)
        self.assertEqual([row["status"] for row in self.gw.usage_report()["recent"]], [502, 502])
        self.configure({"a": {"upstreams": [route("primary"), route("secondary")]}, "b": route("backup")})
        self.open.side_effect = [ConnectionResetError(), answer()]
        self.send()
        row, = self.rows()
        usage, = self.gw.usage_report()["recent"]
        self.assertEqual((row["result"], row["attempts"], usage["failover_hops"]), ("success", 2, 1))

    def test_native_stream_disconnect_on_client_write_is_billed_once(self):
        self.configure()
        self.open.side_effect = [FakeResponse(STREAM, "text/event-stream")]
        with disconnect_body():
            self.send(stream=True)
        row, = self.rows()
        usage, = self.gw.usage_report()["recent"]
        self.assertEqual((row["status"], row["result"], usage["status"]), (499, "disconnected", 499))
        self.assertEqual((row["usage_id"], row["prompt_tokens"], row["completion_tokens"]), (usage["id"], 5, 3))

    def test_malformed_usage_never_erases_good_fields_or_creates_a_second_charge(self):
        self.configure()
        raw = (b'data: {"usage":{"prompt_tokens":5,"completion_tokens":3}}\n\n'
               b'data: {"usage":{"completion_tokens":"NaN"}}\n\n'
               b'data: {"usage":{"completion_tokens":-4,"prompt_tokens":true}}\n\n'
               b'data: {"usage":{"completion_tokens":1e500,"prompt_tokens":999999999999999999999999}}\n\n'
               b'data: {"type":[],"usage":{"completion_tokens":{},"prompt_tokens_details":[]}}')
        self.open.side_effect = [FakeResponse(raw, "text/event-stream")]
        self.assertEqual(self.send(stream=True), raw)
        row, = self.rows()
        usage, = self.gw.usage_report()["recent"]
        self.assertEqual((row["result"], row["usage_id"], usage["status"]), ("success", usage["id"], 200))
        for item in (row, usage):
            self.assertEqual((item["prompt_tokens"], item["completion_tokens"]), (5, 3))

    def test_provider_error_event_is_forwarded_and_billed_once_without_replay(self):
        for frame in (b'event:error\ndata: {"error":{"type":"overloaded_error","message":"private-error"}}\n\n',
                      b'event: error\r\ndata: {"message":"private-error"}\r\n\r\n',
                      b'data: {"error":{"message":"private-error"}}',
                      b'data: {"type":"response.failed","response":{"usage":{"output_tokens":"NaN"}}}'):
            with self.subTest(frame=frame):
                self.configure({"a": {"upstreams": [route("first"), route("second")]}, "b": route("backup")})
                raw = STREAM.split(b"data: [DONE]")[0] + frame
                self.open.side_effect = [FakeResponse(raw, "text/event-stream")]
                self.assertEqual(self.send(stream=True), raw)
                row, = public_decisions(self.rows(), self.config["route_groups"])
                usage, = self.gw.usage_report()["recent"]
                self.assertEqual((row["result"], row["attempts"], row["status"]), ("stream_error", 1, 502))
                self.assertEqual((row["usage_id"], usage["status"]), (usage["id"], 502))
                self.assertEqual((row["prompt_tokens"], row["completion_tokens"]), (5, 3))
                self.assertNotIn("private-error", str(row))

    def test_repeated_tool_arguments_close_the_stream_and_keep_one_partial_receipt(self):
        from tests.test_tool_stream_guard import chat, frame

        self.configure({"a": {"upstreams": [route("first"), route("second")]}, "b": route("backup")})
        head = b'data: {"usage":{"prompt_tokens":5,"completion_tokens":3}}\n\n'
        payload = frame(chat("private-argument" * 8)) * 180
        tail = b"data: [DONE]\n\n"

        class Guarded(FakeResponse):
            reads = 0

            def read1(self, size):
                self.reads += 1
                if self.reads == 1:
                    return head
                if self.reads <= 4:
                    assert len(payload) <= size
                    return payload
                raise AssertionError("read past sustained tool repetition")

        upstream = Guarded(tail, "text/event-stream")
        self.open.side_effect = [upstream]
        with patch.object(Handler, "_run_stream_plugins", autospec=True,
                          side_effect=lambda self, gw, ctx, chunk: chunk) as plugin:
            self.assertEqual(self.send(stream=True), head + payload * 2)
            self.assertEqual(plugin.call_count, 3)
        self.assertTrue(upstream.closed)
        self.assertEqual((self.open.call_count, upstream.reads), (1, 4))
        row, = public_decisions(self.rows(), self.config["route_groups"])
        usage, = self.gw.usage_report()["recent"]
        self.assertEqual((row["result"], row["attempts"], row["status"]), ("stream", 1, 502))
        self.assertEqual((row["usage_id"], usage["status"]), (usage["id"], 502))
        self.assertEqual((row["prompt_tokens"], row["completion_tokens"]), (5, 3))
        self.assertNotIn("private-argument", repr((row, usage)))

    def test_split_frames_keep_usage_across_protocols(self):
        for protocol, frames in (
            ("messages", [{"type": "message_start", "message": {"usage": {
                "input_tokens": 4, "cache_read_input_tokens": 1, "output_tokens": 3}}},
                {"type": "message_delta", "usage": {"output_tokens": "NaN"}}]),
            ("responses", [{"type": "response.failed", "response": {"usage": {
                "input_tokens": 5, "output_tokens": 3, "input_tokens_details": {"cached_tokens": 1}}}}]),
            ("gemini", [{"usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": "3",
                                          "cachedContentTokenCount": 1}},
                        {"candidates": [{"content": 3}], "usageMetadata": {"promptTokenCount": -1}}]),
        ):
            with self.subTest(protocol=protocol):
                tracker = StreamUsageTracker(protocol, 0, clock=lambda: 1)
                for frame in frames:
                    for value in ("data: " + json.dumps(frame) + "\n\n").encode():
                        tracker.feed(bytes([value]))
                stats = tracker.finish()
                self.assertEqual(tracker.failed, protocol == "responses")
                self.assertEqual((stats["prompt_tokens"], stats["completion_tokens"], stats["cached_tokens"]), (5, 3, 1))

    def test_converted_stream_disconnect_keeps_the_completed_ledger_record(self):
        self.configure({"a": route("one", "messages"), "b": route("two", "messages")})
        self.open.side_effect = [FakeResponse(
            b'{"type":"message","role":"assistant","content":[{"type":"text","text":"private-answer"}],'
            b'"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":6}}')]
        with disconnect_body():
            self.send(stream=True)
        row, = self.rows()
        usage, = self.gw.usage_report()["recent"]
        self.assertEqual((row["protocol"], row["native"]), ("chat", "messages"))
        self.assertEqual((row["status"], row["result"]), (499, "disconnected"))
        self.assertEqual((row["usage_id"], row["usage_status"], usage["status"]), (usage["id"], 200, 200))
        self.assertEqual((row["prompt_tokens"], row["completion_tokens"]), (3, 6))

    def test_limiting_plugin_rejects_after_selection_without_an_extra_attempt(self):
        self.configure(plugins=[{"type": "rate_limit", "rpm": 1}])
        self.send(alias="a")
        self.send(status=429)
        row, = self.rows()
        self.assertEqual((row["usage_owner"], row["reasons"], row["status"]), ("member", ["selected", "order"], 429))
        self.assertEqual((row["attempts"], row["native"]), (0, ""))
        self.assertEqual(self.open.call_count, 1)

    def test_concurrent_bound_and_reload_removes_previous_decisions(self):
        self.configure(strategy="rotate")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.send(), range(DECISION_LIMIT + 6)))
        self.assertEqual(len(self.rows()), DECISION_LIMIT)
        self.assertEqual(len({r["usage_id"] for r in self.rows()}), DECISION_LIMIT)
        server = SimpleNamespace(gateway=self.gw)
        reloader = _GatewayReloader(server, lambda: Gateway(self.config, ENV, keys_path=self.keys))
        reloader.reload()
        self.addCleanup(server.gateway.close)
        self.assertEqual(server.gateway.status_snapshot()["group_decisions"], [])

    def test_bridge_owner_only_and_runtime_schema_allowlist(self):
        self.configure()
        self.send()
        snapshot = self.gw.status_snapshot()
        good = snapshot["group_decisions"][0]
        snapshot["group_decisions"] = [dict(good, headers="private-header"),
                                       dict(good, reasons=["private-text", "selected"]),
                                       dict(good, group="group/absent")]
        server = SimpleNamespace(state="synthetic", worker_only=False,
                                 store=SimpleNamespace(owner_id="owner", check_access=lambda actor: None))
        with ExitStack() as stack:
            for name, value in (("gateway_settings_full", ("127.0.0.1", 8771, MASTER, True)),
                                ("_managed_info", (False, None, None, None)), ("_upstream_keys", [PROVIDER]),
                                ("_public_catalog", {"items": []}), ("_gateway_request", snapshot)):
                stack.enter_context(patch.object(bridge, name, return_value=value))
            def status(actor):
                return bridge.handle(server, actor, "GET", "/api/gateway/status", None)
            self.assertEqual(status("owner")["group_decisions"], [good])
            with self.assertRaises(Fault) as denied:
                status("guest")
            self.assertEqual(denied.exception.status, 403)
            server.worker_only = True
            with self.assertRaises(Fault):
                status("owner")
