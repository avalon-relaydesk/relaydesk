"""On a socket-enabled host, exercise two actual loopback HTTP servers with no vendor account."""
from contextlib import ExitStack
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading
import unittest
from urllib import request

from desk.model_gateway import Gateway, Handler


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.last = self.path, payload, self.headers.get("Authorization")
        if self.path == "/v1/responses":
            wire = b'event: response.completed\ndata: {"type":"response.completed"}\n\n'
            media = "text/event-stream"
        else:
            wire = json.dumps({"choices": [{"message": {"role": "assistant", "content": "fixture"},
                                           "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 2, "completion_tokens": 1}}).encode()
            media = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)


class WireTests(unittest.TestCase):
    def test_native_stream_and_translated_tool_request_over_http(self):
        with ExitStack() as stack:
            def serve(handler):
                try:
                    server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), handler))
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EPERM):
                        self.skipTest("当前运行环境禁止创建网络套接字")
                    raise
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                stack.callback(thread.join)
                stack.callback(server.shutdown)
                return server
            upstream = serve(Upstream)
            gateway = serve(Handler)
            key = secrets.token_urlsafe()
            gateway.gateway = Gateway({"models": {"alpha": {"protocols": ["chat", "responses"],
                "base_url_env": "UPSTREAM", "api_key_env": "UPSTREAM_KEY", "model": "provider-fixture"}}},
                {"RELAYDESK_MODEL_KEY": key, "UPSTREAM_KEY": "synthetic-provider-only",
                 "UPSTREAM": f"http://127.0.0.1:{upstream.server_port}/v1"})
            direct = request.build_opener(request.ProxyHandler({}))
            def call(path, payload):
                req = request.Request(f"http://127.0.0.1:{gateway.server_port}/v1/" + path,
                    data=json.dumps(payload).encode(), headers={"Authorization": "Bearer " + key,
                                                               "Content-Type": "application/json"})
                with direct.open(req, timeout=5) as res:
                    return res.read()
            stream = call("responses", {"model": "alpha", "input": "sample", "stream": True})
            self.assertIn(b"event: response.completed", stream)
            data = call("messages", {"model": "alpha", "messages": [{"role": "user", "content": "sample"}],
                        "max_tokens": 12, "tools": [{"name": "sample", "input_schema": {"type": "object"}}]})
            self.assertEqual(json.loads(data)["content"][0]["text"], "fixture")
            path, payload, auth = upstream.last
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(payload["model"], "provider-fixture")
            self.assertEqual(payload["tools"][0]["function"]["name"], "sample")
            self.assertEqual(auth, "Bearer synthetic-provider-only")

            # Verify Gemini translation + /v1/gateway/status + /v1/gateway/usage over real loopback HTTP
            gem_req = request.Request(
                f"http://127.0.0.1:{gateway.server_port}/v1beta/models/alpha:generateContent",
                data=json.dumps({"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}).encode(),
                headers={"x-goog-api-key": key, "Content-Type": "application/json", "X-Avalon-Agent": "gemini-cli"},
            )
            with direct.open(gem_req, timeout=5) as res:
                gem_out = json.loads(res.read())
            self.assertEqual(gem_out["candidates"][0]["content"]["parts"][0]["text"], "fixture")

            usage_req = request.Request(
                f"http://127.0.0.1:{gateway.server_port}/v1/gateway/usage",
                headers={"Authorization": "Bearer " + key},
            )
            with direct.open(usage_req, timeout=5) as res:
                usage_data = json.loads(res.read())
            self.assertGreaterEqual(usage_data["usage_summary"]["total_requests"], 3)
            self.assertIn("gemini-cli", usage_data["by_agent"])

            unrest_req = request.Request(
                f"http://127.0.0.1:{gateway.server_port}/v1/gateway/unrest",
                data=json.dumps({"all": True}).encode(),
                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            )
            with direct.open(unrest_req, timeout=5) as res:
                unrest_out = json.loads(res.read())
            self.assertTrue(unrest_out["unrested"])
