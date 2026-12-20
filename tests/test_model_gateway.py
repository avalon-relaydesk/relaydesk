"""Exercise the HTTP handler and both wire protocols with isolated synthetic credentials."""
from email.message import Message
import io
import json
from types import SimpleNamespace
import tomllib
import unittest
from unittest.mock import patch

from desk.model_config import snippet
from desk.model_gateway import Gateway, Handler


class StreamResponse(io.BytesIO):
    def __init__(self, data, mime):
        super().__init__(data)
        self.headers = Message()
        self.headers["Content-Type"] = mime


class ModelGatewayTests(unittest.TestCase):
    def setUp(self):
        self.secret = "test" * 10
        self.config = {"models": {name: {"base_url_env": "TEST_URL", "api_key_env": "TEST_UPSTREAM",
                  "model": "up-model", "protocols": [name], "translation_max_tokens": 1024}
                  for name in ("chat", "messages", "responses")}}
        self.environ = {"RELAYDESK_MODEL_KEY": self.secret, "TEST_UPSTREAM": "unit-test-provider",
                        "TEST_URL": "https://unit.example/v1"}
        self.gateway = Gateway(self.config, self.environ)
        self.request = None
        self.count = 0
        self.result = {}

    def exchange(self, path, body=None, headers=None, eventstream=None):
        method = "GET" if body is None else "POST"
        raw = b"" if body is None else json.dumps(body).encode()
        headers = {"Authorization": "Bearer " + self.secret, "Content-Type": "application/json",
                   "Content-Length": str(len(raw)), **(headers or {})}
        start = [f"{method} {path} HTTP/1.0", *(f"{k}: {v}" for k, v in headers.items()), "", ""]
        read = io.BytesIO("\r\n".join(start).encode() + raw)
        written = bytearray()
        sock = SimpleNamespace(makefile=lambda *a: read, settimeout=lambda *a: None, sendall=written.extend)
        server = SimpleNamespace(gateway=self.gateway)
        def upstream(req, timeout):
            self.request = req
            self.count += 1
            if eventstream is not None:
                return StreamResponse(eventstream, "text/event-stream")
            return StreamResponse(json.dumps(self.result).encode(), "application/json")
        with patch("desk.model_gateway.request.build_opener", return_value=SimpleNamespace(open=upstream)):
            Handler(sock, ("peer", 1), server)
        header, data = bytes(written).split(b"\r\n\r\n", 1)
        return int(header.split()[1]), data

    def test_authorization_and_no_implicit_routes(self):
        for headers in ({"Authorization": "Bearer wrong"}, {"Origin": "https://example.test"}):
            self.assertEqual(self.exchange("/v1/models", headers=headers)[0], 401)
        self.assertEqual(self.exchange("/v1/models", headers={"Authorization": "", "x-api-key": self.secret})[0], 200)
        self.assertEqual(self.exchange("/v1/messages", {"model": "unlisted"})[0], 404)
        self.assertEqual(self.exchange("/v1/responses", {"model": "chat"})[0], 422)
        self.assertEqual(self.count, 0)

    def test_native_responses_stream_and_anthropic_beta(self):
        wire = b"event: response.completed\ndata: {}\n\n"
        self.assertEqual(self.exchange("/v1/responses", {"model": "responses", "input": "hi",
                         "stream": True, "store": False}, eventstream=wire), (200, wire))
        self.assertEqual(self.request.full_url, "https://unit.example/v1/responses")
        self.assertEqual(json.loads(self.request.data)["store"], False)
        self.assertEqual(self.request.get_header("Authorization"), "Bearer unit-test-provider")
        body = {"model": "messages", "messages": [], "max_tokens": 2, "thinking": {"type": "adaptive"}}
        self.assertEqual(self.exchange("/v1/messages?beta=true", body, {"anthropic-beta": "feature-1"})[0], 200)
        self.assertTrue(self.request.full_url.endswith("/messages?beta=true"))
        self.assertEqual(self.request.get_header("Anthropic-beta"), "feature-1")
        self.assertEqual(self.request.get_header("X-api-key"), "unit-test-provider")
        self.assertIsNone(self.request.get_header("Authorization"))
        self.assertEqual(self.exchange("/v1/messages/count_tokens", body)[0], 200)

    def test_anthropic_text_and_tools_to_openai_and_back(self):
        tool = {"name": "lookup", "input_schema": {"type": "object"}}
        self.result = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
             {"id": "t2", "type": "function", "function": {"name": "lookup", "arguments": '{"v": 2}'}}]},
             "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 12, "completion_tokens": 3}}
        body = {"model": "chat", "system": "rules", "max_tokens": 20, "tools": [tool], "messages": [
            {"role": "user", "content": "ask"}, {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "lookup", "input": {"v": 1}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]}
        status, data = self.exchange("/v1/messages", body)
        self.assertEqual(status, 200)
        result = json.loads(data)
        self.assertEqual(result["stop_reason"], "tool_use")
        self.assertEqual(result["content"][0]["input"], {"v": 2})
        out = json.loads(self.request.data)
        self.assertEqual(out["messages"][-1], {"role": "tool", "tool_call_id": "t1", "content": "ok"})
        self.assertEqual(out["tools"][0]["function"]["parameters"], tool["input_schema"])
        status, data = self.exchange("/v1/messages", body | {"stream": True})
        self.assertEqual(status, 200)
        self.assertIn(b"event: message_stop", data)
        self.assertIn(b"input_json_delta", data)

    def test_openai_text_and_tools_to_anthropic_and_back(self):
        self.result = {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                       "usage": {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 2}}
        body = {"model": "messages", "messages": [{"role": "user", "content": "hello"}], "stream": True,
                "stream_options": {"include_usage": True}, "tools": [{"type": "function", "function": {
                    "name": "who", "parameters": {"type": "object"}}}]}
        status, stream = self.exchange("/v1/chat/completions", body)
        self.assertEqual(status, 200)
        self.assertIn(b'"content": "hi"', stream)
        self.assertIn(b'"prompt_tokens": 5', stream)
        self.assertTrue(stream.endswith(b"data: [DONE]\n\n"))
        forwarded = json.loads(self.request.data)
        self.assertEqual(forwarded["max_tokens"], 1024)
        self.assertEqual(forwarded["tools"][0]["input_schema"], {"type": "object"})
        self.assertNotIn("stream", forwarded)

    def test_reject_unrepresentable_controls_before_call(self):
        messages = [{"role": "user", "content": "hello"}]
        for path, body in [("/v1/messages", {"model": "chat", "messages": messages, "max_tokens": 10,
                                             "thinking": {"type": "adaptive"}}),
                           ("/v1/chat/completions", {"model": "messages", "messages": messages, "logprobs": True}),
                           ("/v1/messages/count_tokens", {"model": "chat", "messages": messages}),
                           ("/v1/messages?beta=true", {"model": "chat", "messages": messages})]:
            self.assertEqual(self.exchange(path, body)[0], 422)
        self.assertEqual(self.count, 0)
        with self.assertRaises(ValueError):
            Gateway(self.config, self.environ | {"TEST_URL": "http://not-local.example/v1"})

    def test_configuration_includes_only_the_gateway_key_reference(self):
        config = tomllib.loads(snippet("codex", "alias", 8771))
        self.assertEqual(config["model_provider"], "relaydesk")
        self.assertEqual(config["model"], "alias")
        self.assertEqual(config["model_providers"]["relaydesk"]["wire_api"], "responses")
        self.assertIn("key_env: RELAYDESK_MODEL_KEY", snippet("hermes", "alias", 8771))
        self.assertIn("ANTHROPIC_AUTH_TOKEN=", snippet("claude", "alias", 8771))
        with self.assertRaises(ValueError):
            snippet("claude", "x; pwd", 8771)

    def test_gemini_endpoints_translate_to_chat_messages_and_native_gemini(self):
        # GET /v1beta/models works with x-goog-api-key header
        status, data = self.exchange(
            "/v1beta/models",
            headers={"Authorization": "", "x-goog-api-key": self.secret},
        )
        self.assertEqual(status, 200)
        models_payload = json.loads(data)
        self.assertTrue(any(m["name"] == "models/chat" for m in models_payload["models"]))

        # Gemini client -> OpenAI Chat upstream (text + functionCall/functionResponse)
        self.result = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": '{"k": 7}'}}
                    ],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 11, "completion_tokens": 4},
        }
        gem_body = {
            "systemInstruction": {"parts": [{"text": "be brief"}]},
            "contents": [
                {"role": "user", "parts": [{"text": "find k"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {"k": 1}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "lookup", "response": {"result": "found"}}}]},
            ],
            "tools": [{"functionDeclarations": [{"name": "lookup", "parameters": {"type": "object"}}]}],
            "generationConfig": {"maxOutputTokens": 256, "temperature": 0.2},
        }
        st, raw = self.exchange(
            "/v1beta/models/chat:generateContent",
            gem_body,
            headers={"Authorization": "", "x-goog-api-key": self.secret},
        )
        self.assertEqual(st, 200)
        resp = json.loads(raw)
        self.assertEqual(resp["candidates"][0]["content"]["parts"][0]["functionCall"], {"name": "lookup", "args": {"k": 7}})
        self.assertEqual(resp["usageMetadata"]["promptTokenCount"], 11)
        sent = json.loads(self.request.data)
        self.assertEqual(sent["messages"][0], {"role": "system", "content": "be brief"})
        self.assertEqual(sent["messages"][-1]["role"], "tool")
        self.assertEqual(sent["messages"][-1]["content"], "found")

        # Gemini streamGenerateContent -> Anthropic Messages upstream -> Gemini SSE
        self.result = {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "gemini-stream-ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 9, "output_tokens": 6},
        }
        st_s, stream_raw = self.exchange(
            "/v1beta/models/messages:streamGenerateContent?alt=sse",
            {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            headers={"Authorization": "", "x-goog-api-key": self.secret},
        )
        self.assertEqual(st_s, 200)
        self.assertIn(b"gemini-stream-ok", stream_raw)
        self.assertIn(b'"promptTokenCount": 9', stream_raw)

        # Native Gemini upstream route
        gem_cfg = {"models": {"gem": {
            "base_url_env": "TEST_URL", "api_key_env": "TEST_UPSTREAM",
            "model": "gemini-2.5-pro", "protocols": ["gemini"],
        }}}
        self.gateway = Gateway(gem_cfg, self.environ)
        self.result = {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "native-gem"}]}, "finishReason": "STOP", "index": 0}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3, "totalTokenCount": 8},
        }
        st_n, raw_n = self.exchange("/v1beta/models/gem:generateContent", {"contents": [{"role": "user", "parts": [{"text": "ping"}]}]})
        self.assertEqual(st_n, 200)
        self.assertEqual(json.loads(raw_n)["candidates"][0]["content"]["parts"][0]["text"], "native-gem")
        self.assertTrue(self.request.full_url.endswith("/models/gemini-2.5-pro:generateContent"))
        self.assertEqual(self.request.get_header("X-goog-api-key"), "unit-test-provider")
        sent_native = json.loads(self.request.data)
        self.assertNotIn("model", sent_native)
        self.assertNotIn("stream", sent_native)

    def test_responses_translation_to_chat_and_messages(self):
        # Responses client -> Chat upstream (sync + tool call + stream)
        self.result = {
            "choices": [{
                "message": {"role": "assistant", "content": "resp-ok"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2},
        }
        body = {
            "model": "chat",
            "instructions": "system rule",
            "input": "hello responses",
            "max_output_tokens": 64,
        }
        st, raw = self.exchange("/v1/responses", body)
        self.assertEqual(st, 200)
        parsed = json.loads(raw)
        self.assertEqual(parsed["object"], "response")
        self.assertEqual(parsed["output_text"], "resp-ok")
        self.assertEqual(parsed["usage"]["input_tokens"], 7)
        sent = json.loads(self.request.data)
        self.assertEqual(sent["messages"][0], {"role": "system", "content": "system rule"})
        self.assertEqual(sent["messages"][1], {"role": "user", "content": "hello responses"})

        # Responses client -> Anthropic Messages upstream with stream=True
        self.result = {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "via-messages"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 6, "output_tokens": 3},
        }
        st_m, stream_m = self.exchange("/v1/responses", {"model": "messages", "input": "hi", "stream": True})
        self.assertEqual(st_m, 200)
        self.assertIn(b"event: response.output_text.delta", stream_m)
        self.assertIn(b"via-messages", stream_m)
        self.assertIn(b"event: response.completed", stream_m)

        # Chat client -> Responses-only upstream
        self.result = {
            "id": "resp_1",
            "object": "response",
            "status": "completed",
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "from-resp"}]}],
            "usage": {"input_tokens": 8, "output_tokens": 4, "input_tokens_details": {"cached_tokens": 2}},
        }
        st_c, raw_c = self.exchange("/v1/chat/completions", {"model": "responses", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(st_c, 200)
        chat_out = json.loads(raw_c)
        self.assertEqual(chat_out["choices"][0]["message"]["content"], "from-resp")
        self.assertEqual(chat_out["usage"]["prompt_tokens"], 8)
        self.assertEqual(chat_out["usage"]["completion_tokens"], 4)

    def test_live_sse_usage_parsing_and_thinking_signature_stripping(self):
        # Native OpenAI Chat SSE with usage chunk records real tokens + TTFT + TPS
        chat_sse = (
            b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"hel"},"finish_reason":null}]}\n\n'
            b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n'
            b'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":42,"completion_tokens":18,"prompt_tokens_details":{"cached_tokens":10}}}\n\n'
            b'data: [DONE]\n\n'
        )
        st, _ = self.exchange("/v1/chat/completions", {"model": "chat", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                              headers={"X-Avalon-Agent": "codex", "X-Avalon-Roundtable": "rt-99", "X-Avalon-Handoff": "ho-12"},
                              eventstream=chat_sse)
        self.assertEqual(st, 200)

        # Native Anthropic Messages SSE with message_start + message_delta usage
        anth_sse = (
            b'event: message_start\n'
            b'data: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":30,"cache_read_input_tokens":5,"output_tokens":0}}}\n\n'
            b'event: content_block_delta\n'
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"yo"}}\n\n'
            b'event: message_delta\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":12}}\n\n'
            b'event: message_stop\n'
            b'data: {"type":"message_stop"}\n\n'
        )
        st2, _ = self.exchange("/v1/messages", {"model": "messages", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 50, "stream": True},
                               eventstream=anth_sse)
        self.assertEqual(st2, 200)

        usage = self.gateway.usage_report()
        self.assertEqual(usage["usage_summary"]["prompt_tokens"], 42 + 35)
        self.assertEqual(usage["usage_summary"]["completion_tokens"], 18 + 12)
        self.assertEqual(usage["usage_summary"]["cached_tokens"], 10 + 5)
        self.assertGreater(usage["usage_summary"]["avg_tps"], 0.0)
        recent_chat = next(r for r in usage["recent"] if r["protocol"] == "chat")
        self.assertEqual(recent_chat["roundtable_id"], "rt-99")
        self.assertEqual(recent_chat["handoff_id"], "ho-12")
        self.assertEqual(recent_chat["agent"], "codex")

        # Thinking block response translation (Anthropic thinking with signature -> OpenAI reasoning_content without signature)
        self.result = {
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "step by step", "signature": "foreign-sig-xyz"},
                {"type": "redacted_thinking", "data": "opaque-blob"},
                {"type": "text", "text": "final answer"},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 9},
        }
        st3, raw3 = self.exchange("/v1/chat/completions", {"model": "messages", "messages": [{"role": "user", "content": "think"}]})
        self.assertEqual(st3, 200)
        out3 = json.loads(raw3)
        self.assertEqual(out3["choices"][0]["message"]["content"], "final answer")
        self.assertEqual(out3["choices"][0]["message"]["reasoning_content"], "step by step")
        self.assertNotIn("foreign-sig-xyz", raw3.decode())
        self.assertNotIn("opaque-blob", raw3.decode())
