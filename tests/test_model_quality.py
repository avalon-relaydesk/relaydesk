"""Offline model-quality receipts, routing protection, and raw upstream identity checks."""
from email.message import Message
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError

from desk.model_gateway import Gateway
from desk.model_plugins import GatewayPlugin
from desk.model_usage import UsageLedger, UsageRecord
from tests.test_gateway_keys_and_compat import FakeResponse, _exchange

ENV = {"RELAYDESK_MODEL_KEY": "synthetic-owner-key-for-guards", "TEST_KEY": "synthetic-upstream-key"}
CHAT = "/v1/chat/completions"
RESP = "/v1/responses"
MSG = "/v1/messages"
GEM = "/v1beta/models/route:generateContent"


def target(proto, model="configured"):
    return {"model": model, "base_url": "https://unit.invalid/v1", "protocols": [proto], "api_key_env": "TEST_KEY"}


def answer(model="configured"):
    return FakeResponse(json.dumps({"model": model, "choices": [
        {"message": {"role": "assistant", "content": "private response"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 7, "completion_tokens_details": {"reasoning_tokens": 4}},
        "system_fingerprint": "opaque-private-fingerprint"}).encode())


class ModelQualityTests(unittest.TestCase):
    def config(self, *nodes, guard="observe", **extra):
        self.sent = []
        self.reply = lambda: answer()
        self.gw = self.enterContext(Gateway({"models": {"route": {"upstreams": list(nodes),
            "quality_guard": guard}}, **extra}, ENV))

    def send(self, path, payload, status=200, headers=None):
        body = json.dumps({"model": "route", **payload}).encode()
        def opened(req, timeout):
            self.sent.append(req)
            return self.reply()
        code, hdrs, result = _exchange(self.gw, "POST", path, body, {
            "Authorization": "Bearer " + ENV["RELAYDESK_MODEL_KEY"], "Content-Type": "application/json",
            "Content-Length": str(len(body)), **(headers or {})}, opener_fn=opened)
        self.assertEqual(code, status, result)
        row = self.gw.usage_report()["recent"][0]
        return row["quality"], result, hdrs

    def test_raw_json_model_seen_before_alias_conversion_and_mask(self):
        self.config(target("chat"), plugins=[{"type": "privacy_guard", "mode": "mask", "denylist": ["private-site"]}])
        self.reply = lambda: answer("returned-snapshot")
        q, raw, headers = self.send(RESP, {"input":"private-site", "previous_response_id":"resp_private_example",
                                           "reasoning":{"effort":"high"}})
        self.assertNotIn(b"private-site", self.sent[0].data)
        self.assertEqual(json.loads(raw)["model"], "route")
        self.assertEqual(q["reported"], "returned-snapshot")
        self.assertEqual(q["target"], "configured")
        self.assertEqual(q["input"], q["after_mask"])
        self.assertEqual(q["input"]["effort"], "high")
        self.assertEqual(q["reasoning_tokens"], 4)
        self.assertEqual(q["issues"], ["parameter_loss", "model_difference"])
        self.assertEqual(set(q["loss"]), {"reasoning", "previous_response_id"})
        self.assertIn("reasoning", headers["x-avalon-stripped-fields"])
        for secret in ("private", *ENV.values()):
            self.assertNotIn(secret, json.dumps(self.gw.usage_report()))

    def test_strict_rejects_loss_before_open_on_every_protocol(self):
        for path, proto, body in [
            (CHAT, "messages", {"messages":[],"max_tokens":2000,"reasoning_effort":"high"}),
            (MSG, "chat", {"messages":[],"max_tokens":2000,"output_config":{"effort":"high"}}),
            (RESP, "chat", {"input":"test", "previous_response_id":"opaque"}),
            (RESP, "chat", {"input":"test", "reasoning":{"effort":"medium"}}),
            (RESP, "chat", {"input":[{"type":"reasoning","encrypted_content":"opaque"}]}),
            (GEM, "chat", {"contents":[], "generationConfig":{"thinkingConfig":{"thinkingBudget":2000}}}),
            (GEM, "chat", {"contents":[{"parts":[{"text":"test","thoughtSignature":"opaque"}]}]}),
            (MSG, "chat", {"messages":[{"role":"user","content":[{"type":"tool_result","tool_use_id":"ref"}]}]}),
        ]:
            with self.subTest(body=body):
                self.config(target(proto),guard="strict")
                q, _, _ = self.send(path,body,422)
                self.assertEqual(self.sent, [])
                self.assertEqual(q["state"], "blocked")
                self.assertNotIn("opaque", json.dumps(q))

    def test_existing_strict_mode_cannot_silently_remove_reasoning_or_gemini_controls(self):
        self.config(target("chat"), protocol_compat_mode="strict")
        for path, body in [(GEM, {"contents":[],"generationConfig":{"thinkingConfig":{"thinkingLevel":"HIGH"}}}),
                           (RESP, {"input":"x","reasoning":{"effort":"high"}}),
                           (RESP, {"input":"x","previous_response_id":"opaque"})]:
            q, _, _ = self.send(path, body, 422)
            self.assertTrue(q["blocked"])
            self.assertTrue(q["loss"])
        self.assertFalse(self.sent)

    def test_gemini_loss_appears_on_caller_and_ledger(self):
        self.config(target("chat"))
        q, _, hdrs = self.send(GEM, {"contents":[{"role":"user","parts":[{"text":"test"}]}],
                                     "generationConfig":{"thinkingConfig":{"thinkingBudget":456}}})
        self.assertEqual(q["loss"], ["thinkingConfig"])
        self.assertEqual(q["input"], {"budget":456})
        self.assertIn("thinkingConfig", hdrs["x-avalon-stripped-fields"])

    def test_multiple_headers_order_and_absent_optional_evidence(self):
        self.config(target("messages"),guard="strict")
        self.reply = lambda: FakeResponse(b'{"type":"message","role":"assistant","content":[]}')
        q, _, _ = self.send(MSG, {"messages":[],"max_tokens":22,"thinking":{"type":"adaptive"}},headers={
            "Anthropic-Beta":"feature-A","anthropic-beta":"feature-B","X-Forwarded-For":"192.0.2.7"})
        self.assertEqual(self.sent[0].get_header("Anthropic-beta"),"feature-A, feature-B")
        self.assertIsNone(self.sent[0].get_header("X-forwarded-for"))
        self.assertEqual(q["header_changes"]["anthropic-beta"],"preserved")
        self.assertNotIn("feature-",json.dumps(q))
        self.assertEqual(q["state"],"unknown")
        self.assertFalse(q["issues"])

    def test_mixed_pool_native_before_strict_pin_and_group_and_auto(self):
        self.config(target("chat"),target("responses"),guard="strict",models={
            "route":{"quality_guard":"strict","upstreams":[target("chat"),target("responses")],"stays":"strict"},
            "other":target("chat", "configured")},route_groups={"group/test":{"members":["route","other"]}})
        self.reply = lambda: FakeResponse(b'{"model":"different","reasoning":{"effort":"low"}}')
        for alias in ("route", "group/test", "auto/configured"):
            q, _, _ = self.send(RESP, {"model":alias, "input":"x","reasoning":{"effort":"high"}},
                                headers={"X-Avalon-Session":"same-session"})
            self.assertTrue(self.sent[-1].full_url.endswith("responses"))
            self.assertTrue(q["protected"])
            self.assertEqual(q["state"],"warning")
            self.assertIn("effort_difference", q["issues"])

    def test_mutating_plugin_and_retry_cannot_drop_controls(self):
        class RemoveLimit(GatewayPlugin):
            def before_upstream(self, ctx, headers, body):
                body.pop("max_tokens",None)
                return headers,body
        self.config(target("chat"), guard="strict")
        self.gw.plugins.append(RemoveLimit())
        q, _, _ = self.send(CHAT, {"messages":[],"max_tokens":42},422)
        self.assertIn("output_limit",q["loss"])
        self.assertEqual(len(self.sent),0)
        self.config(target("responses"),target("responses","fallback"),guard="strict")
        def fail():
            raise HTTPError("https://unit.invalid",503,"",Message(),None)
        self.reply = fail
        q, _, _ = self.send(RESP, {"input":[{"type":"reasoning","encrypted_content":"opaque"}]},422)
        self.assertEqual(len(self.sent),1)
        self.assertEqual(q["state"],"blocked")

    def test_native_and_converted_sse_receive_one_receipt_without_buffering(self):
        for path, proto, payload, events in [
            (CHAT,"chat",{"messages":[]},[{"model":"returned","choices":[{"delta":{"tool_calls":[{"index":0}]}}]}]),
            (RESP,"responses",{"input":"x"},[{"type":"response.created","response":{"model":"returned"}},
                {"type":"response.completed","response":{"usage":{"output_tokens_details":{"reasoning_tokens":4}}}}]),
            (MSG,"messages",{"messages":[],"max_tokens":100},[{"type":"message_start","message":{"model":"returned"}}]),
            (GEM.replace(":generateContent",":streamGenerateContent?alt=sse"),"gemini",{"contents":[]},
             [{"modelVersion":"returned","usageMetadata":{"thoughtsTokenCount":4}}]),
        ]:
            self.config(target(proto))
            wire = b"".join(b"data: "+json.dumps(event).encode()+b"\r\n\r\n" for event in events)
            self.reply = lambda: FakeResponse(wire, "text/event-stream")
            q, raw, _ = self.send(path, dict(payload,stream=True))
            self.assertEqual(wire,raw)
            self.assertEqual(q["reported"],"returned")
            if proto in ("gemini","responses"):
                self.assertEqual(q["reasoning_tokens"],4)
            self.assertEqual(self.gw.usage_report()["usage_summary"]["total_requests"],1)
        self.config(target("chat"))
        q, raw, _ = self.send(RESP, {"stream":True,"input":"x"})
        self.assertEqual(q["reported"],"configured")
        self.assertIn(b"response.completed",raw)

    def test_probe_index_has_no_retry_or_route_redirect_and_epoch_expires(self):
        self.config(target("chat"),target("chat","second"))
        probe = self.gw.probe_epoch + ".1"
        self.send(CHAT,{"messages":[]},409,{"X-Avalon-Probe":"obsolete.1"})
        self.assertFalse(self.sent)
        def fail():
            raise HTTPError("https://unit.invalid",503,"",Message(),None)
        self.reply = fail
        q, _, _ = self.send(CHAT,{"messages":[]},503,{"X-Avalon-Probe":probe})
        self.assertTrue(q["probe"])
        self.assertEqual(len(self.sent),1)
        self.assertEqual(json.loads(self.sent[0].data)["model"],"second")
        self.assertNotIn("X-avalon-probe",dict(self.sent[0].header_items()))

    def test_legacy_ledger_survives_new_side_table(self):
        with TemporaryDirectory() as folder:
            p = Path(folder)/"usage.sqlite"
            with UsageLedger(p) as ledger:
                ledger.record(UsageRecord("alias","old","one","chat"))
                ledger._conn.execute("DROP TABLE request_quality")
            with UsageLedger(p) as ledger:
                self.assertNotIn("quality",ledger.recent()[0])
                ledger.record(UsageRecord("alias","new","two","chat"),quality={"state":"observed"})
                self.assertEqual(ledger.recent()[0]["quality"]["state"],"observed")

    def test_context_comparison_after_privacy_and_before_each_send(self):
        class EditHistory(GatewayPlugin):
            def before_upstream(self, ctx, headers, body):
                body["messages"][0]["content"] = "overwritten"
                return headers, body

        class DropHistory(GatewayPlugin):
            def before_route(self, ctx, payload):
                payload["messages"].pop(0)
                return payload

        self.config(target("chat"), guard="strict",
                    plugins=[{"type":"privacy_guard", "mode":"mask", "denylist":["private-site"]}])
        payload = {"messages": [{"role":"user", "content":"private-site"},
                                {"role":"assistant", "content":"hello"}, {"role":"user", "content":"continue"}]}
        q, _, _ = self.send(CHAT, payload)
        self.assertNotIn(b"private-site", self.sent[0].data)
        self.assertEqual(q["loss"], [])
        self.gw.plugins.append(EditHistory())
        q, _, _ = self.send(CHAT, payload, 422)
        self.assertIn("messages", q["loss"])
        self.assertEqual(len(self.sent), 1)
        self.gw.plugins[-1] = DropHistory()
        q, _, _ = self.send(CHAT, payload, 422)
        self.assertIn("messages", q["route_loss"])
        self.assertEqual(len(self.sent), 1)
        for private in ("private-site", "overwritten", "continue", "hello"):
            self.assertNotIn(private, json.dumps(self.gw.usage_report()))

    def test_previous_response_is_not_portable_to_a_second_node(self):
        self.config(target("responses"), target("responses","second"), guard="strict")
        def fail():
            raise HTTPError("https://unit.invalid", 503, "", Message(), None)
        self.reply = fail
        q, _, _ = self.send(RESP, {"input":"x", "previous_response_id":"resp-opaque"}, 422)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(q["attempts"][0]["target"], q["target"])
        self.assertIn("node_bound_context", q["loss"])
        self.assertNotIn("resp-opaque", json.dumps(q))

    def test_strict_beta_query_prefers_matching_native_node(self):
        self.config(target("chat"), target("messages"), guard="strict")
        self.reply = lambda: FakeResponse(b'{"model":"configured","content":[]}')
        q, _, _ = self.send(MSG + "?beta=true", {"messages":[], "max_tokens":200})
        self.assertTrue(self.sent[0].full_url.endswith("/messages?beta=true"))
        self.assertEqual(q["attempts"][0]["index"], 1)
        self.assertEqual(q["loss"], [])

    def test_strict_keeps_native_beta_and_does_not_propagate_address(self):
        self.config(target("responses"), guard="strict")
        q, _, _ = self.send(RESP, {"input":"x", "reasoning":{"effort":"high"}}, headers={
            "OpenAI-Beta":"feature-mini", "openai-beta":"feature-large", "X-Forwarded-For":"192.0.2.4",
            "Forwarded":"for=192.0.2.5", "X-Real-IP":"192.0.2.6", "User-Agent":"legitimate-client"})
        self.assertEqual(self.sent[0].get_header("Openai-beta"), "feature-mini, feature-large")
        self.assertEqual(self.sent[0].get_header("User-agent"), "legitimate-client")
        self.assertEqual(q["header_changes"]["openai-beta"], "preserved")
        for name in ("forwarded","x-forwarded-for","x-real-ip"):
            self.assertEqual(q["header_changes"][name], "removed")
        self.assertNotIn("192.0.2.", json.dumps(q))
        self.assertNotIn("feature-mini", json.dumps(q))
        self.assertNotIn("legitimate-client", json.dumps(q))

    def test_ordinary_receipts_are_filtered_before_limit_and_probes_stay_metered(self):
        with UsageLedger() as ledger:
            ordinary = UsageRecord("route", "ordinary", "first", "chat")
            ledger.record(ordinary, quality={"state":"observed"})
            for i in range(240):
                ledger.record(UsageRecord("route", "synthetic", "second", "chat"), quality={"probe":True})
            self.assertTrue(ledger.recent(limit=1)[0]["quality"]["probe"])
            report = ledger.report(limit=1, include_probes=False)
            self.assertEqual(report["recent"][0]["model"], "ordinary")
            self.assertEqual(report["usage_summary"]["total_requests"], 241)

    def test_agent_cannot_enumerate_diagnostic_nodes_or_pin_upstream(self):
        with TemporaryDirectory() as temp:
            self.config(target("chat"), keys_path=str(Path(temp) / "keys.json"))
            _, managed = self.gw.key_store.create_key(label="user", agent_id="writer")
            headers = {"Authorization": "Bearer " + managed}
            code, _, _ = _exchange(self.gw, "GET", "/v1/gateway/fingerprint", headers=headers)
            self.assertEqual(code, 403)
            self.send(CHAT, {"messages":[]}, 403, headers | {"X-Avalon-Probe": self.gw.probe_epoch + ".0"})
            self.assertFalse(self.sent)
            code, _, body = _exchange(self.gw, "GET", "/v1/gateway/fingerprint",
                headers={"Authorization": "Bearer " + ENV["RELAYDESK_MODEL_KEY"]})
            self.assertEqual(code, 200)
            for private in [*ENV.values(), "unit.invalid", managed]:
                self.assertNotIn(private.encode(),body)

    def test_stream_terminal_warnings_are_advisory_and_do_not_change_bytes(self):
        self.config(target("chat"), guard="strict")
        stream = b'data: {"model":"configured","choices":[{"delta":{"content":"one"}}]}\n\n'
        for ended in (True, False):
            raw = stream + (b"data: [DONE]\n\n" if ended else b"")
            self.reply = lambda: FakeResponse(raw, "text/event-stream")
            q, wire, _ = self.send(CHAT, {"messages":[], "stream":True})
            self.assertEqual(wire, raw)
            self.assertEqual(q["stream_complete"], ended)
            self.assertEqual("missing_terminal" in q["issues"], not ended)

    def test_final_version_header_and_native_prepare_match_transport(self):
        from desk.model_gateway import RequestError
        self.config(target("messages"), guard="strict", plugins=[
            {"type":"header_inject", "headers":{"Anthropic-Version":"changed"}}])
        q, _, _ = self.send(MSG, {"messages":[], "max_tokens":64}, 422, {"anthropic-version":"original"})
        self.assertFalse(self.sent)
        self.assertEqual(q["header_changes"]["anthropic-version"], "changed")
        self.assertIn("anthropic-version", q["loss"])
        self.config(target("chat"), guard="strict")
        body = {"model":"route", "input":"x", "reasoning":{"effort":"high"}}
        with self.assertRaises(RequestError) as error:
            self.gw.prepare("responses", body, {})
        self.assertEqual(error.exception.status, 422)
        self.config(target("chat"), target("responses"), guard="strict")
        req, translated = self.gw.prepare("responses", body, {})
        self.assertFalse(translated)
        self.assertEqual(json.loads(req.data)["reasoning"], {"effort":"high"})

    def test_no_credential_reflected_from_provider_model_or_rejected_alias(self):
        self.config(target("chat"))
        for secret in ENV.values():
            self.reply = lambda: answer(secret)
            q, _, _ = self.send(CHAT, {"messages":[]})
            self.assertNotIn("reported", q)
            self.send(CHAT, {"model": secret, "messages":[]}, 404)
            self.assertNotIn(secret, json.dumps(self.gw.usage_report()))

    def test_egress_labels_only_describe_the_selected_transport(self):
        from unittest.mock import patch
        from urllib.request import Request
        from desk.model_quality import network_path
        req = Request("https://unit.invalid/v1/messages")
        self.assertEqual(network_path(req), "direct")
        self.assertEqual(network_path(req, local=True), "local")
        req.set_proxy("local-proxy.invalid:9999", "http")
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(network_path(req), "system_proxy")
        with patch.dict("os.environ", {"HTTPS_PROXY":"http://local-proxy.invalid:9999"}):
            self.assertEqual(network_path(req), "environment_proxy")
