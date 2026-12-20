"""End-to-end stdio and Streamable HTTP MCP tests for desk.handoff_mcp."""
import asyncio
from contextlib import closing
from http.client import HTTPConnection
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from desk.admin import init
from desk.handoff_mcp import RelayMCPBridge, client_config, create_http_server, init_actor
from desk.server import Relay
from desk.worker import Client


ROOT = Path(__file__).resolve().parents[1]
HAS_MCP = importlib.util.find_spec("mcp") is not None


class HandoffMCPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        self.created = init_actor(self.state, "antigravity", name="Antigravity", location="Linux", scopes=["demo"])
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.relay.server_port}"
        self.owner = Client(self.url, (self.state / "tokens/owner").read_text().strip())

    def tearDown(self):
        self.relay.shutdown()
        self.relay.server_close()
        self.tmp.cleanup()

    def test_init_actor_idempotent_and_client_config_generation(self):
        self.assertEqual(self.created["status"], "created")
        second = init_actor(self.state, "antigravity", name="Antigravity", location="Linux", scopes=["demo"])
        self.assertEqual(second["status"], "exists")
        codex_cmd = client_config("codex", repo_root=ROOT, state=self.state, actor="backend", url=self.url)
        self.assertIn("codex mcp add", codex_cmd)
        self.assertIn("desk.handoff_mcp", codex_cmd)
        agy_json = json.loads(client_config("antigravity", repo_root=ROOT, state=self.state, actor="antigravity", url=self.url))
        self.assertIn("avalon-antigravity", agy_json["mcpServers"])

        codex_http = client_config("codex", actor="backend", transport="http", mcp_url="http://127.0.0.1:8775/mcp")
        self.assertIn("--url http://127.0.0.1:8775/mcp", codex_http)
        self.assertIn("RELAYDESK_ACTOR_TOKEN", codex_http)
        agy_http = json.loads(client_config("antigravity", actor="antigravity", transport="http",
                                            mcp_url="http://127.0.0.1:8775/mcp"))
        self.assertEqual(agy_http["mcpServers"]["avalon-antigravity"]["url"], "http://127.0.0.1:8775/mcp")
        self.assertIn("RELAYDESK_ACTOR_TOKEN",
                      agy_http["mcpServers"]["avalon-antigravity"]["headers"]["Authorization"])

    def _start_mcp_http(self):
        srv = create_http_server(self.url, "127.0.0.1", 0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def _mcp_http_post(self, port, payload, token=None, headers=None):
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        if token is not None:
            req_headers["Authorization"] = "Bearer " + token
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request("POST", "/mcp", body=body, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, resp.getheader("Content-Type", ""), raw

    def test_streamable_http_mcp_multi_actor_and_security(self):
        srv = self._start_mcp_http()
        backend_token = (self.state / "tokens/backend").read_text(encoding="utf-8").strip()
        agy_token = (self.state / "tokens/antigravity").read_text(encoding="utf-8").strip()

        # Health check works without auth; GET /mcp returns 405; missing/invalid auth returns 401.
        with closing(HTTPConnection("127.0.0.1", srv.server_port, timeout=5)) as conn:
            conn.request("GET", "/healthz")
            r = conn.getresponse()
            self.assertEqual(r.status, 200)
            self.assertTrue(json.loads(r.read())["ok"])
        with closing(HTTPConnection("127.0.0.1", srv.server_port, timeout=5)) as conn:
            conn.request("GET", "/mcp")
            self.assertEqual(conn.getresponse().status, 405)

        init_req = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}}}
        self.assertEqual(self._mcp_http_post(srv.server_port, init_req)[0], 401)
        self.assertEqual(self._mcp_http_post(srv.server_port, init_req, token="invalid-token")[0], 401)
        self.assertEqual(self._mcp_http_post(srv.server_port, init_req, token=backend_token,
                                             headers={"Origin": "https://evil.example"})[0], 403)

        # Standard Streamable HTTP lifecycle for backend actor.
        st, _, raw = self._mcp_http_post(srv.server_port, init_req, token=backend_token)
        self.assertEqual(st, 200)
        init_res = json.loads(raw)["result"]
        self.assertEqual(init_res["protocolVersion"], "2025-03-26")
        self.assertEqual(init_res["serverInfo"]["name"], "avalon-relaydesk")

        st, _, raw = self._mcp_http_post(srv.server_port, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                                         token=backend_token)
        self.assertEqual(st, 202)
        self.assertEqual(raw, b"")

        st, _, raw = self._mcp_http_post(srv.server_port, {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                                         token=backend_token)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["result"], {})

        st, _, raw = self._mcp_http_post(srv.server_port, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                                         token=backend_token)
        self.assertEqual(st, 200)
        tool_names = {t["name"] for t in json.loads(raw)["result"]["tools"]}
        self.assertIn("relay_whoami", tool_names)
        self.assertIn("handoff_create", tool_names)
        self.assertIn("roundtable_speak", tool_names)

        # Same HTTP server resolves each Bearer token to its own RelayDesk identity.
        st, _, raw = self._mcp_http_post(
            srv.server_port,
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "relay_whoami", "arguments": {}}},
            token=backend_token,
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["result"]["structuredContent"]["id"], "backend")

        st, _, raw = self._mcp_http_post(
            srv.server_port,
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "relay_whoami", "arguments": {}}},
            token=agy_token,
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["result"]["structuredContent"]["id"], "antigravity")

        # Cross-actor handoff over unified Streamable HTTP MCP.
        st, _, raw = self._mcp_http_post(
            srv.server_port,
            {
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {
                    "name": "handoff_create",
                    "arguments": {
                        "to_actor": "antigravity",
                        "project": "http-mcp-demo",
                        "goal": "验证 Streamable HTTP 跨 Agent 交接",
                        "gave": [{"kind": "status", "summary": "HTTP MCP 端口已就绪"}],
                        "withheld": [],
                        "key": "http-mcp-h1",
                    },
                },
            },
            token=backend_token,
        )
        self.assertEqual(st, 200)
        created = json.loads(raw)["result"]
        self.assertFalse(created["isError"])
        hid = created["structuredContent"]["id"]

        st, _, raw = self._mcp_http_post(
            srv.server_port,
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
             "params": {"name": "handoff_take", "arguments": {"handoff_id": hid, "key": "http-mcp-t1"}}},
            token=agy_token,
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["result"]["structuredContent"]["status"], "taken")

        # Unknown tool / method error codes.
        st, _, raw = self._mcp_http_post(
            srv.server_port,
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
            token=backend_token,
        )
        self.assertEqual(json.loads(raw)["error"]["code"], -32602)
        st, _, raw = self._mcp_http_post(
            srv.server_port,
            {"jsonrpc": "2.0", "id": 9, "method": "unknown/method"},
            token=backend_token,
        )
        self.assertEqual(json.loads(raw)["error"]["code"], -32601)

        with closing(HTTPConnection("127.0.0.1", srv.server_port, timeout=5)) as conn:
            conn.request("DELETE", "/mcp", headers={"Authorization": "Bearer " + backend_token})
            self.assertEqual(conn.getresponse().status, 204)

    @unittest.skipUnless(HAS_MCP, "requires official mcp SDK (.mcp-venv)")
    def test_official_sdk_streamable_http_client(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import httpx2, streamable_http_client

        srv = self._start_mcp_http()
        agy_token = (self.state / "tokens/antigravity").read_text(encoding="utf-8").strip()

        async def run():
            async with httpx2.AsyncClient(
                headers={"Authorization": "Bearer " + agy_token},
                trust_env=False,
            ) as http_client:
                async with streamable_http_client(
                    f"http://127.0.0.1:{srv.server_port}/mcp",
                    http_client=http_client,
                ) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        tools = {t.name for t in (await session.list_tools()).tools}
                        self.assertIn("relay_whoami", tools)
                        who = await session.call_tool("relay_whoami", {})
                        self.assertFalse(who.is_error)
                        self.assertEqual(who.structured_content["id"], "antigravity")

        asyncio.run(run())

    def test_bridge_handoff_and_roundtable_without_sdk(self):
        codex_bridge = RelayMCPBridge(self.url, (self.state / "tokens/backend").read_text().strip(), "backend")
        agy_bridge = RelayMCPBridge(self.url, (self.state / "tokens/antigravity").read_text().strip(), "antigravity")
        self.assertEqual(codex_bridge.call("relay_whoami", {})["id"], "backend")

        created = codex_bridge.call("handoff_create", {
            "to_actor": "antigravity",
            "project": "side-project",
            "goal": "接手 API 重构",
            "gave": [{"kind": "status", "summary": "路由层已拆出"}],
            "withheld": [{"item": "本地 .env", "reason": "含测试凭据"}],
            "key": "mcp-b1",
        })
        taken = agy_bridge.call("handoff_take", {"handoff_id": created["id"], "key": "mcp-t1"})
        self.assertEqual(taken["status"], "taken")

        rt = self.owner.call("/api/roundtables", {
            "topic": "MCP 跨端圆桌实测",
            "participants": ["backend", "antigravity"],
        })
        self.assertEqual(len(agy_bridge.call("roundtable_list", {})["roundtables"]), 1)
        spoken = agy_bridge.call("roundtable_speak", {
            "roundtable_id": rt["id"],
            "text": "Antigravity 通过 MCP 入席圆桌发言。",
            "stance": "analysis",
            "key": "rt-mcp-1",
        })
        self.assertEqual(len(spoken["turns"]), 1)

    @unittest.skipUnless(HAS_MCP, "requires official mcp SDK (.mcp-venv)")
    def test_real_stdio_mcp_codex_to_antigravity_handoff(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def run():
            codex_params = StdioServerParameters(
                command=sys.executable,
                args=["-P", "-m", "desk.handoff_mcp", "serve",
                      "--url", self.url, "--actor", "backend",
                      "--token-file", str(self.state / "tokens/backend")],
                env={"PYTHONPATH": str(ROOT)},
            )
            agy_params = StdioServerParameters(
                command=sys.executable,
                args=["-P", "-m", "desk.handoff_mcp", "serve",
                      "--url", self.url, "--actor", "antigravity",
                      "--token-file", str(self.state / "tokens/antigravity")],
                env={"PYTHONPATH": str(ROOT)},
            )
            async with stdio_client(codex_params) as (r1, w1), ClientSession(r1, w1) as codex_sess:
                await codex_sess.initialize()
                tools = {t.name for t in (await codex_sess.list_tools()).tools}
                self.assertTrue({"relay_whoami", "handoff_create", "handoff_inbox", "handoff_take",
                                 "handoff_read", "handoff_ack_guidance",
                                 "handoff_request_context", "handoff_deliver_context", "handoff_finish",
                                 "roundtable_list", "roundtable_read", "roundtable_speak"} <= tools)

                res = await codex_sess.call_tool("handoff_create", {
                    "to_actor": "antigravity",
                    "project": "other-repo",
                    "goal": "继续开发支付回调重试逻辑",
                    "gave": [{"kind": "status", "summary": "重试表结构已落库", "ref": "db/schema.sql"}],
                    "withheld": [{"item": "个人草稿对话", "reason": "只传必要进度"}],
                    "key": "stdio-h1",
                })
                self.assertFalse(res.is_error)
                hid = res.structured_content["id"]

            async with stdio_client(agy_params) as (r2, w2), ClientSession(r2, w2) as agy_sess:
                await agy_sess.initialize()
                inbox = await agy_sess.call_tool("handoff_inbox", {"role": "inbox"})
                self.assertFalse(inbox.is_error)
                self.assertEqual([h["id"] for h in inbox.structured_content["handoffs"]], [hid])

                taken = await agy_sess.call_tool("handoff_take", {"handoff_id": hid, "key": "stdio-t1"})
                self.assertFalse(taken.is_error)
                self.assertEqual(taken.structured_content["project"], "other-repo")

                note = self.owner.call(f"/api/handoffs/{hid}/guidance", {
                    "kind": "correction", "text": "只用测试回调，不发起真实交易", "key": "stdio-update",
                })
                updated = await agy_sess.call_tool("handoff_read", {"handoff_id": hid})
                self.assertFalse(updated.is_error)
                self.assertEqual(updated.structured_content["guidance"][0]["id"], note["id"])
                ack = await agy_sess.call_tool("handoff_ack_guidance", {
                    "handoff_id": hid, "note_id": note["id"], "lease": taken.structured_content["lease"],
                })
                self.assertFalse(ack.is_error)
                self.assertTrue(self.owner.call(f"/api/handoffs/{hid}")["guidance"][0]["acknowledged_at"])

                done = await agy_sess.call_tool("handoff_finish", {
                    "handoff_id": hid,
                    "summary": "已完成重试逻辑并通过回归测试",
                    "verification": "pytest 12 passed",
                    "lease": taken.structured_content["lease"],
                    "key": "stdio-f1",
                })
                self.assertFalse(done.is_error)
                self.assertTrue(done.structured_content["archived"])

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
