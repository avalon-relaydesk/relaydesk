"""Real loopback JSON/SSE and strictly mocked public DNS/TLS. No external services."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import socket
import threading
import time
import unittest
from unittest.mock import Mock, patch

from desk import external_mcp_transport as transport
from desk.store import Fault


class _Server(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, dict(self.headers), request))
        method = request["method"]
        code, response = 200, {"jsonrpc": "2.0", "id": request.get("id")}
        case = self.server.case
        if isinstance(case, int):
            code, response = case, {"error": "private-detail"}
        elif method == "initialize":
            response["result"] = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "private-detail"},
                                  "capabilities": {"tools": {}}, "instructions": "private-detail"}
            if case == "version":
                response["result"]["protocolVersion"] = "not-a-protocol"
            if case == "notifications":
                response = {"jsonrpc": "2.0", "id": 1, "method": "sampling/createMessage", "params": {}}
            if case == "oversize":
                response["result"]["instructions"] = "a" * 280000
            if case == "timeout":
                time.sleep(.25)
        elif method == "notifications/initialized":
            code = 202
        else:
            first = "cursor" not in request["params"]
            if case == "wrong-id":
                response["id"] = True
            response["result"] = {"tools": [{"name": "read" if first else "search", "description": "private-detail",
                                              "inputSchema": {"type": "object", "description": "private-detail"}}]}
            if first:
                response["result"]["tools"].extend([
                    {"name": "sk-syntheticSecret1234"}, {"name": "<script>"}, {"name": "mcpSessionSecret"},
                ])
            if first or case == "cycle":
                response["result"]["nextCursor"] = "not-for-display"
        data = json.dumps(response).encode() if code != 202 else b""
        event = case == "sse" and code == 200
        if event:
            data = (b': heartbeat\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
                    b'event: message\r\ndata: ' + data + b'\r\n\r\n')
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/event-stream" if event else "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            if method == "initialize":
                self.send_header("Mcp-Session-Id", "mcpSessionSecret")
            if code == 302:
                self.send_header("Location", "/not-allowed")
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass


class LocalDiscoveryTests(unittest.TestCase):
    def setUp(self):
        with patch("socket.getfqdn", return_value="localhost"):
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Server)
        worker = threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.item = {"url": f"http://127.0.0.1:{self.server.server_port}/team/mcp", "id": "demo", "auth": False}

    def run_check(self, case):
        self.server.case = case
        self.server.calls = []
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:0", "RELAYDESK_ACTOR_TOKEN": "private-actor"}):
            result = transport.check(self.item)
        view = json.dumps(result)
        for private in ("private-detail", "not-for-display", "syntheticSecret", "mcpSessionSecret", "script"):
            self.assertNotIn(private, view)
        return result

    def test_real_json_and_sse_handshake_session_pagination_no_tools_call(self):
        for case in ("json", "sse"):
            with self.subTest(case=case):
                result = self.run_check(case)
                self.assertEqual(result, {"protocol": "2025-06-18", "status": "ok", "tools": ["read", "search"], "hidden": 3})
                self.assertEqual([c[2]["method"] for c in self.server.calls],
                                 ["initialize", "notifications/initialized", "tools/list", "tools/list"])
                self.assertNotIn("id", self.server.calls[1][2])
                self.assertEqual(self.server.calls[-1][2]["params"], {"cursor": "not-for-display"})
                for i, (path, headers, _) in enumerate(self.server.calls):
                    self.assertEqual(path, "/team/mcp")
                    self.assertNotIn("Authorization", headers)
                    if i:
                        self.assertEqual(headers["Mcp-Session-Id"], "mcpSessionSecret")
                        self.assertEqual(headers["MCP-Protocol-Version"], "2025-06-18")

    def test_http_failures_do_not_follow_redirect_or_leak_details(self):
        for status, result in ((301, "blocked"), (302, "blocked"), (401, "denied"), (403, "denied"),
                               (404, "expired"), (410, "expired"), (500, "invalid")):
            self.assertEqual(self.run_check(status), {"status": result})
            self.assertEqual(len(self.server.calls), 1)

    def test_bad_rpc_invalid_protocol_unsupported_server_requests_and_limits(self):
        for case in ("version", "wrong-id", "notifications", "oversize", "cycle"):
            self.assertEqual(self.run_check(case), {"status": "invalid"}, case)
        with patch.object(transport, "_DEADLINE", .1):
            self.assertEqual(self.run_check("timeout"), {"status": "timeout"})


class TransportTests(unittest.TestCase):
    def test_strict_url_no_userinfo_query_private_host_or_special_ip_syntax(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")):
            for raw in (
                "https://token@test.test/mcp", "https://tools.example.com/mcp?token=abc",
                "http://localhost:8080/mcp#x", "https://host.test:4438/mcp", "https://host.test/../mcp",
                "https://127.0.0.1/mcp", "https://metadata.google.internal/mcp", "https://127.0.0.1.nip.io/mcp",
                "http://127.0.0.2:8888/mcp", "http://2130706433:8100/mcp", "http://localhost:80/mcp",
                "http://[::ffff:127.0.0.1]:2345/mcp", "http://localhost:8500/healthz",
                "https://tools.test/%2e%2e/mcp", "https://tools.test/sk-checkTestSecret1/mcp",
                "http://127.0.0.1:8866/mcp\n", "stdio://localhost/node", "file:///mcp",
            ):
                with self.assertRaises(Fault, msg=raw):
                    transport.endpoint(raw)
            self.assertEqual(transport.endpoint("http://localhost:10000/v2/mcp"), "http://127.0.0.1:10000/v2/mcp")
            self.assertEqual(transport.endpoint("https://TOOLS.EXAMPLE.com:443/a-b/mcp/"), "https://tools.example.com/a-b/mcp/")

    def test_mixed_dns_refuses_every_address_before_dialing(self):
        item = {"url": "https://tools.example.com/mcp", "auth": False}
        for ip in ("127.0.0.1", "10.0.1.2", "169.254.169.254", "::1", "::ffff:10.0.0.2", "64:ff9b::a00:1"):
            answers = [(0, 0, 0, "", (i, 443)) for i in ("8.8.8.8", ip)]
            with patch("socket.getaddrinfo", return_value=answers), patch.object(transport, "_dial") as dial:
                self.assertEqual(transport.check(item), {"status": "blocked"})
                dial.assert_not_called()

    def test_public_tls_uses_one_pinned_answer_per_session_and_dedicated_env(self):
        item = {"url": "https://tools.example.com/mcp", "auth": True, "id": "test-id"}
        variable = transport.token_variable(item)
        answers = [(socket.AF_INET, 0, 0, "", ("8.8.8.8", 443))]
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "protocolVersion": "2025-06-18", "capabilities": {},
        }}).encode()
        replies = [
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body,
            b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n",
        ]
        fake_socket = Mock()
        fake_socket.makefile.side_effect = [io.BytesIO(b) for b in replies]
        tls = Mock()
        tls.wrap_socket.return_value = fake_socket
        with patch("socket.getaddrinfo", side_effect=[answers]) as dns, \
                patch.object(transport, "_dial") as dial, patch("ssl.create_default_context", return_value=tls):
            with patch.dict(os.environ, {variable: "", "RELAYDESK_ACTOR_TOKEN": "private-actor"}):
                self.assertEqual(transport.check(item), {"status": "missing_token"})
            dns.assert_not_called()
            with patch.dict(os.environ, {variable: "synthetic-test-credential", "RELAYDESK_ACTOR_TOKEN": "private-actor"}):
                self.assertEqual(transport.check(item)["status"], "ok")
            self.assertEqual(dns.call_count, 1)
            self.assertEqual([call.args[0] for call in dial.call_args_list], [("8.8.8.8", 443)] * 2)
            self.assertTrue(all(c.kwargs["server_hostname"] == "tools.example.com" for c in tls.wrap_socket.call_args_list))
            payload = b"".join(call.args[0] for call in fake_socket.sendall.call_args_list)
            self.assertIn(b"Authorization: Bearer synthetic-test-credential", payload)
            self.assertNotIn(b"private-actor", payload)
