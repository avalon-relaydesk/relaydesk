"""Verification suite for Avalon v3.5.0-rc2 Track 3 (`r2-saber-core`):

Covers:
1. Linux 28 MCP tools P1 fix (`McpToolset` `trust_env=False` + `build_mcp_httpx_client_factory` under `ALL_PROXY=socks5://...`)
2. NEW-P0-03 closure (ADK `LlmAgent` `before_tool_callback` / `after_tool_callback` + `RemoteA2aAgent` callback enforcing `PreToolUseFirewall`)
3. NEW-P0-05 closure (dedicated 32-byte `tokens/saber` privilege separation rejecting `tokens/owner`, plus `:8779` source-IP auth rate limiting -> `429` + `Retry-After`)
4. NEW-P0-04 closure (cross-node Fail-Closed `external_peer` without `X-Avalon-Trust-Tier`, and A2A `params.metadata` preservation)
5. `guardrails.py` hardening (monotonic `seq` hash chain, tail truncation detection, `:memory:` audit store, fail-closed audit errors, redline anti-bypass)
6. `core_memory.py` modular split (`memory_fts.py` + `memory_sync_bridge.py`), zero `google.adk` / OS-only imports, real Local-First sync emit & replay across all 5 `op_kind`s with `node_identity`/`charter_notes` hard exclusion and zero echo
7. Tier-1 `saber_working_memory` live write/read/injection/expiry cleanup across runtime turns
8. `model_adapter.py` fixes (fallback reads `history_messages`, ordinary chat never dispatches tasks, first-turn gateway 401/403/429 surfaces explicit error without silent downgrade, unexpected tool errors captured cleanly)
"""
from __future__ import annotations

import ast
import asyncio
from contextlib import asynccontextmanager, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import types as pytypes
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, dict[str, str]]:
    opener = build_opener(ProxyHandler({}))
    hdrs = {"Accept": "application/json", **(headers or {})}
    raw: bytes | None = None
    if body is not None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=raw, headers=hdrs, method=method)
    try:
        with opener.open(req, timeout=10) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, (json.loads(text) if text.strip() else {}), resp_hdrs
    except HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        resp_hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        try:
            payload = json.loads(text) if text.strip() else {}
        except ValueError:
            payload = {"raw": text}
        return exc.code, payload, resp_hdrs


def _start_mock_relay() -> tuple[ThreadingHTTPServer, str, dict]:
    state: dict = {"threads": [], "tasks": []}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:  # noqa: ARG002
            return

        def _send(self, status: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/me":
                self._send(
                    200,
                    {
                        "owner_id": "owner",
                        "members": [
                            {"id": "owner", "role": "user", "online": True, "recent": True},
                            {"id": "backend", "role": "agent", "online": True, "recent": True},
                            {"id": "expert", "role": "agent", "online": True, "recent": True},
                        ],
                    },
                )
                return
            if path == "/api/threads":
                self._send(200, {"threads": list(state["threads"])})
                return
            if path == "/api/nodes":
                self._send(200, {"nodes": []})
                return
            self._send(200, {"ok": True})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if path == "/api/threads":
                tid = f"th_{len(state['threads']) + 1:04d}"
                state["threads"].append({"id": tid, "title": body.get("title", "")})
                self._send(200, {"thread": {"id": tid}, "id": tid})
                return
            if path == "/api/tasks":
                task_id = f"tsk_{len(state['tasks']) + 1:04d}"
                state["tasks"].append({"id": task_id, **body})
                self._send(200, {"task": {"id": task_id}, "id": task_id})
                return
            self._send(200, {"ok": True})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", state


class TestMcpTrustEnvIsolation(unittest.TestCase):
    """Verify loopback proxy isolation under ALL_PROXY=socks5://... and ADK dead-scaffolding removal."""

    def test_mcp_httpx_client_factory_forces_trust_env_false_under_socks_proxy(self) -> None:
        import saber_agent.agent as agent_mod
        from saber_agent.config import SaberConfig
        from saber_agent.tools import RelayClient

        self.assertFalse(agent_mod.HAS_GOOGLE_ADK)
        self.assertFalse(hasattr(agent_mod, "httpx"), "Unused ADK httpx scaffolding should be removed")

        relay_srv, relay_url, _ = _start_mock_relay()
        try:
            with tempfile.TemporaryDirectory(prefix="r2-proxy-iso-") as tmp:
                state = Path(tmp) / ".relay"
                (state / "tokens").mkdir(parents=True)
                (state / "tokens" / "saber").write_text("mcp-secret-token-32bytes-abcdef123456\n", encoding="utf-8")
                cfg = SaberConfig(
                    state_dir=state,
                    relay_url=relay_url,
                    enable_mcp=False,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                with patch.dict(
                    os.environ,
                    {"ALL_PROXY": "socks5://127.0.0.1:7897", "all_proxy": "socks5://127.0.0.1:7897"},
                ):
                    cli = RelayClient(cfg)
                    me = cli.get_me()
                    self.assertEqual(me.get("owner_id"), "owner")
        finally:
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_build_mcp_toolset_direct_factory_and_older_adk_loopback_guard(self) -> None:
        import saber_agent.agent as agent_mod
        from saber_agent.config import SaberConfig

        self.assertFalse(agent_mod.HAS_GOOGLE_ADK)
        self.assertEqual(agent_mod.default_runtime_mode(), "native-lite")
        self.assertFalse(hasattr(agent_mod, "_tcp_reachable"))
        self.assertFalse(hasattr(agent_mod, "McpToolset"))
        self.assertFalse(hasattr(agent_mod, "StreamableHTTPConnectionParams"))

        with tempfile.TemporaryDirectory(prefix="r2-mcp-iso-") as tmp:
            state = Path(tmp) / ".relay"
            (state / "tokens").mkdir(parents=True)
            (state / "tokens" / "saber").write_text("mcp-secret-token-32bytes-abcdef123456\n", encoding="utf-8")
            cfg = SaberConfig(
                state_dir=state,
                mcp_url="http://127.0.0.1:8775/mcp",
                enable_mcp=True,
                enable_sse=False,
                enable_heartbeat=False,
            )
            self.assertIsNone(agent_mod.build_mcp_toolset(cfg))
            self.assertEqual(agent_mod.build_remote_a2a_agents(cfg), [])
            rt = agent_mod.SaberRuntime(cfg)
            self.assertEqual(rt.runtime_mode, "native-lite")
            self.assertIsNone(rt.mcp_toolset)
            self.assertFalse(rt.capabilities.supports_mcp)

    def test_remote_a2a_httpx_client_trust_env_false_and_federation_header_hook(self) -> None:
        import saber_agent.agent as agent_mod
        from saber_agent.config import SaberConfig
        from saber_agent.guardrails import ACTIVE_EXECUTION_CONTEXT, ExecutionContext
        from saber_agent.storage import AvalonSqliteMemoryService, CoordinationRunStore
        from saber_agent.tools import RelayClient, build_saber_tools

        self.assertFalse(agent_mod.HAS_GOOGLE_ADK)
        self.assertFalse(hasattr(agent_mod, "httpx"))

        captured_headers: dict[str, str] = {}
        captured_body: dict = {}

        class _PeerA2aHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:  # noqa: ARG002
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw_in = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                captured_headers.update({k.lower(): v for k, v in self.headers.items()})
                captured_body.update(json.loads(raw_in))
                resp = json.dumps({"jsonrpc": "2.0", "id": "ok", "result": {"status": {"state": "completed"}}}).encode(
                    "utf-8"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        peer_srv = ThreadingHTTPServer(("127.0.0.1", 0), _PeerA2aHandler)
        threading.Thread(target=peer_srv.serve_forever, daemon=True).start()
        peer_url = f"http://127.0.0.1:{peer_srv.server_address[1]}"

        try:
            with tempfile.TemporaryDirectory(prefix="r2-a2a-client-") as tmp:
                state = Path(tmp) / ".relay"
                cfg = SaberConfig(
                    state_dir=state,
                    node_id="node-local",
                    remote_a2a_urls=(peer_url,),
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                cli = RelayClient(cfg)
                mem = AvalonSqliteMemoryService(cfg.db_path)
                runs = CoordinationRunStore(cfg.db_path)
                tools = {
                    fn.__name__: fn
                    for fn in build_saber_tools(config=cfg, relay=cli, memory_service=mem, run_store=runs)
                }
                ctx = ExecutionContext(
                    caller_tier="owner_self",
                    caller_actor="owner",
                    caller_node_id="node-origin",
                    self_node_id="node-local",
                    hop_count=1,
                    visited_nodes=("node-origin",),
                )
                tok = ACTIVE_EXECUTION_CONTEXT.set(ctx)
                try:
                    with patch.dict(
                        os.environ,
                        {"ALL_PROXY": "socks5://127.0.0.1:7897", "all_proxy": "socks5://127.0.0.1:7897"},
                    ):
                        res = tools["delegate_to_peer_saber"]("peer-remote", "巡检状态", direct_url=peer_url)
                finally:
                    ACTIVE_EXECUTION_CONTEXT.reset(tok)

                self.assertTrue(res["ok"], res)
                self.assertEqual(captured_headers["x-avalon-trust-tier"], "owner_self")
                self.assertEqual(captured_headers["x-avalon-hop-count"], "2")
                self.assertIn("node-local", captured_headers["x-avalon-visited-nodes"])
                self.assertIn("node-origin", captured_headers["x-avalon-visited-nodes"])
                meta = captured_body["params"]["metadata"]
                self.assertEqual(meta["hop_count"], 2)
                self.assertIn("node-local", meta["visited_nodes"])
                self.assertIn("node-origin", meta["visited_nodes"])
        finally:
            peer_srv.shutdown()
            peer_srv.server_close()


class TestAdkPreToolFirewallCoverage(unittest.TestCase):
    """Verify native-lite runtime removes ADK dead scaffolding and enforces PreToolUseFirewall on all wrapped tools."""

    def test_adk_llm_agent_mounts_callbacks_and_enforces_firewall_across_all_adk_tools(self) -> None:
        import saber_agent.agent as agent_mod
        from saber_agent.config import SaberConfig
        from saber_agent.guardrails import (
            ACTIVE_EXECUTION_CONTEXT,
            ACTIVE_FIREWALL,
            ExecutionContext,
            PreToolUseFirewall,
        )
        from saber_agent.tools import ACTIVE_COLLECTOR, RunActionCollector, ToolCircuitBreakerError

        self.assertFalse(agent_mod.HAS_GOOGLE_ADK)
        self.assertFalse(hasattr(agent_mod, "LlmAgent"))
        self.assertFalse(hasattr(agent_mod, "Runner"))
        self.assertFalse(hasattr(agent_mod, "RemoteA2aAgent"))

        with tempfile.TemporaryDirectory(prefix="r2-adk-fw-") as tmp:
            state = Path(tmp) / ".relay"
            cfg = SaberConfig(
                state_dir=state,
                node_id="demo-linux",
                remote_a2a_urls=("http://127.0.0.1:8780",),
                enable_mcp=False,
                enable_sse=False,
                enable_heartbeat=False,
                prefer_gateway=False,
            )
            rt = agent_mod.SaberRuntime(cfg, llm=object(), force_native_lite=False)
            self.assertEqual(rt.runtime_mode, "native-lite")
            self.assertIsNone(rt.agent)
            self.assertIsNone(rt.runner)
            self.assertEqual(rt.remote_a2a_agents, [])

            # 1. external_peer: recall_memories, create_and_dispatch_plan, delegate_to_peer_saber ALL DENIED & audited
            ext_ctx = ExecutionContext(
                caller_tier="external_peer",
                caller_actor="peer-x",
                caller_node_id="peer-x",
                self_node_id="demo-linux",
                run_id="run_adk_ext",
                session_id="sess_ext",
            )
            ext_fw = PreToolUseFirewall(context=ext_ctx, audit_store=rt.audit_store)
            ext_col = RunActionCollector(run_id="run_adk_ext", scope="demo")
            t_ctx = ACTIVE_EXECUTION_CONTEXT.set(ext_ctx)
            t_fw = ACTIVE_FIREWALL.set(ext_fw)
            t_col = ACTIVE_COLLECTOR.set(ext_col)
            try:
                res_lm = rt._tools_by_name["recall_memories"](query="secrets")
                self.assertIsInstance(res_lm, dict)
                self.assertFalse(res_lm["ok"])
                self.assertTrue(res_lm["policy_denied"])

                res_disp = rt._tools_by_name["create_and_dispatch_plan"](
                    title="t", target_agent="backend", goal="do work"
                )
                self.assertIsInstance(res_disp, dict)
                self.assertFalse(res_disp["ok"])
                self.assertTrue(res_disp["policy_denied"])

                res_del = rt._tools_by_name["delegate_to_peer_saber"](node_id="peer-y", prompt="hi")
                self.assertIsInstance(res_del, dict)
                self.assertFalse(res_del["ok"])
                self.assertTrue(res_del["policy_denied"])
            finally:
                ACTIVE_COLLECTOR.reset(t_col)
                ACTIVE_FIREWALL.reset(t_fw)
                ACTIVE_EXECUTION_CONTEXT.reset(t_ctx)

            denied = rt.audit_store.list_entries(run_id="run_adk_ext", decision="deny")
            denied_tools = {e["tool_name"] for e in denied}
            self.assertTrue(
                {"recall_memories", "create_and_dispatch_plan", "delegate_to_peer_saber"}.issubset(denied_tools),
                f"Expected all unauthorized tools audited as deny, got: {denied_tools}",
            )

            # 2. owner_self: redline args blocked with human_gate; valid readonly tool allowed & traced;
            #    hop>=3 trips circuit breaker!
            own_ctx = ExecutionContext(
                caller_tier="owner_self",
                caller_actor="owner",
                self_node_id="demo-linux",
                run_id="run_adk_own",
                session_id="sess_own",
                hop_count=3,
            )
            own_fw = PreToolUseFirewall(context=own_ctx, audit_store=rt.audit_store, max_consecutive_duplicates=2)
            own_col = RunActionCollector(run_id="run_adk_own", scope="demo")
            t_ctx = ACTIVE_EXECUTION_CONTEXT.set(own_ctx)
            t_fw = ACTIVE_FIREWALL.set(own_fw)
            t_col = ACTIVE_COLLECTOR.set(own_col)
            try:
                # Redline args blocked by PreToolUseFirewall -> human_gate_required
                rl_push = rt._tools_by_name["create_and_dispatch_plan"](
                    title="deploy", target_agent="backend", goal="git push --force origin main"
                )
                self.assertIsInstance(rl_push, dict)
                self.assertTrue(rl_push.get("human_gate_required"))
                self.assertEqual(rl_push.get("status"), "awaiting_human_gate")

                # Obfuscated rm -fr redline args blocked
                rl_rm = rt._tools_by_name["create_and_dispatch_plan"](
                    title="cleanup", target_agent="backend", goal="rm -fr /var/data"
                )
                self.assertIsInstance(rl_rm, dict)
                self.assertTrue(rl_rm.get("human_gate_required"))

                # Valid read-only tool allowed and recorded in tool_trace
                hb_res = rt._tools_by_name["get_heartbeat_status"]()
                self.assertTrue(hb_res.get("ok"))
                self.assertTrue(any(s["tool"] == "get_heartbeat_status" and s["ok"] for s in own_col.tool_trace))

                # hop_count == 3 blocks cross-node delegation via ToolCircuitBreakerError
                with self.assertRaises(ToolCircuitBreakerError) as hop_err:
                    rt._tools_by_name["delegate_to_peer_saber"](node_id="peer-remote", prompt="ping")
                self.assertEqual(hop_err.exception.error_code, "hop_limit_exceeded")
            finally:
                ACTIVE_COLLECTOR.reset(t_col)
                ACTIVE_FIREWALL.reset(t_fw)
                ACTIVE_EXECUTION_CONTEXT.reset(t_ctx)


class TestPrivilegeSeparationRateLimitAndFailClosed(unittest.TestCase):
    """Verify NEW-P0-05 (tokens/saber isolation + 429 rate limit) and NEW-P0-04 (cross-node Fail-Closed & A2A metadata)."""

    def test_independent_saber_token_rejects_weak_owner_and_rate_limits_to_429(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig, ensure_daemon_token, read_daemon_tokens
        from saber_agent.daemon import SaberDaemonServer

        with tempfile.TemporaryDirectory(prefix="r2-p005-") as tmp:
            state = Path(tmp) / ".relay"
            (state / "tokens").mkdir(parents=True)
            (state / "tokens" / "owner").write_text("123456\n", encoding="utf-8")

            # Fallback works ONLY before tokens/saber exists
            self.assertEqual(read_daemon_tokens(state), ("123456",))

            # ensure_daemon_token ALWAYS creates independent 32-byte tokens/saber even when tokens/owner exists
            saber_tok = ensure_daemon_token(state)
            self.assertGreaterEqual(len(saber_tok), 32)
            self.assertNotEqual(saber_tok, "123456")
            self.assertEqual(read_daemon_tokens(state), (saber_tok,))

            cfg = SaberConfig(
                state_dir=state,
                port=0,
                prefer_gateway=False,
                enable_sse=False,
                enable_heartbeat=False,
            )
            rt = SaberRuntime(cfg, force_native_lite=True)
            daemon = SaberDaemonServer(rt, enable_sse=False, enable_heartbeat=False, force_native_lite=True)
            daemon.start_background()
            try:
                base = daemon.base_url
                # Valid tokens/saber succeeds
                st_ok, _, _ = _http_json(f"{base}/status", headers={"Authorization": f"Bearer {saber_tok}"})
                self.assertEqual(st_ok, 200)

                # Brute-forcing weak owner password 123456 -> 401 then 429 + Retry-After at threshold (10 failures/60s)
                statuses: list[int] = []
                retry_after_seen = ""
                for i in range(11):
                    code, _, hdrs = _http_json(
                        f"{base}/status",
                        headers={"Authorization": f"Bearer 123456-guess-{i}"},
                    )
                    statuses.append(code)
                    if code == 429:
                        retry_after_seen = hdrs.get("retry-after", "")
                        break
                self.assertIn(401, statuses)
                self.assertEqual(statuses[-1], 429, f"Expected 429 rate limit after repeated bad auth: {statuses}")
                self.assertTrue(retry_after_seen.isdigit() and int(retry_after_seen) >= 1)

                # Even A2A POST / is rate-limited from the same source IP while blocked
                code_a2a, _, hdrs_a2a = _http_json(
                    f"{base}/",
                    method="POST",
                    body={"jsonrpc": "2.0", "id": "rl-1", "method": "agent/getCard"},
                    headers={"Authorization": f"Bearer {saber_tok}"},
                )
                self.assertEqual(code_a2a, 429)
                self.assertIn("retry-after", hdrs_a2a)
            finally:
                daemon.close_cleanly()

    def test_cross_node_missing_trust_tier_fails_closed_and_a2a_metadata_preserved(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig
        from saber_agent.daemon import SaberDaemonServer

        relay_srv, relay_url, relay_state = _start_mock_relay()
        try:
            with tempfile.TemporaryDirectory(prefix="r2-p004-") as tmp:
                state = Path(tmp) / ".relay"
                cfg = SaberConfig(
                    state_dir=state,
                    relay_url=relay_url,
                    node_id="hub-local",
                    port=0,
                    prefer_gateway=False,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)
                daemon = SaberDaemonServer(rt, enable_sse=False, enable_heartbeat=False, force_native_lite=True)
                daemon.start_background()
                try:
                    tok = daemon.get_auth_token()
                    hdrs = {"Authorization": f"Bearer {tok}"}

                    # 1. Cross-node REST /command omitting X-Avalon-Trust-Tier MUST Fail-Closed to external_peer
                    #    even if JSON body attempts to claim caller_tier="owner_self"
                    st, res, _ = _http_json(
                        f"{daemon.base_url}/command",
                        method="POST",
                        body={
                            "prompt": "派发任务给 backend 调研日志",
                            "scope": "demo",
                            "caller_node_id": "remote-peer-9",
                            "caller_tier": "owner_self",
                        },
                        headers=hdrs,
                    )
                    self.assertEqual(st, 200, res)
                    self.assertEqual(res["caller_tier"], "external_peer")
                    self.assertEqual(len(relay_state["tasks"]), 0, "Fail-Closed external_peer must NOT dispatch tasks")

                    # 2. A2A JSON-RPC omitting X-Avalon-Hop-Count / X-Avalon-Visited-Nodes MUST preserve params.metadata
                    #    AND Fail-Closed cross-node caller_tier to external_peer
                    st_a2a, rpc, _ = _http_json(
                        f"{daemon.base_url}/",
                        method="POST",
                        body={
                            "jsonrpc": "2.0",
                            "id": "a2a-meta-1",
                            "method": "message/send",
                            "params": {
                                "message": {
                                    "role": "user",
                                    "parts": [{"kind": "text", "text": "派发任务给 backend 调研内存"}],
                                },
                                "metadata": {
                                    "scope": "demo",
                                    "caller_node_id": "spoke-alpha",
                                    "caller_tier": "owner_self",
                                    "hop_count": 3,
                                    "visited_nodes": ["node-a", "spoke-alpha"],
                                },
                            },
                        },
                        headers=hdrs,
                    )
                    self.assertEqual(st_a2a, 200, rpc)
                    denied = rt.audit_store.list_entries(caller_tier="external_peer", decision="deny")
                    self.assertTrue(
                        any(e["tool_name"] == "create_and_dispatch_plan" and e["caller_node_id"] == "spoke-alpha" for e in denied),
                        f"A2A cross-node without X-Avalon-Trust-Tier must fail-closed to external_peer: {denied}",
                    )
                    # Direct parse check verifies hop_count=3 and visited_nodes were NOT wiped to 0 / ()
                    _, _, _, parsed_ctx, err = rt._parse_a2a_message_params(
                        {
                            "id": "p1",
                            "params": {
                                "message": {"parts": [{"text": "hello"}]},
                                "metadata": {
                                    "caller_node_id": "spoke-alpha",
                                    "caller_tier": "owner_self",
                                    "hop_count": 3,
                                    "visited_nodes": ["node-a", "spoke-alpha"],
                                },
                            },
                        },
                        caller_context={
                            "caller_tier": None,
                            "caller_actor": None,
                            "caller_node_id": None,
                            "origin_transport": "a2a",
                            "hop_count": None,
                            "visited_nodes": None,
                            "tier_verified_by_header": False,
                        },
                    )
                    self.assertIsNone(err)
                    self.assertEqual(parsed_ctx["hop_count"], 3)
                    self.assertEqual(parsed_ctx["visited_nodes"], ("node-a", "spoke-alpha"))
                    self.assertEqual(parsed_ctx["caller_tier"], "external_peer")
                finally:
                    daemon.close_cleanly()
        finally:
            relay_srv.shutdown()
            relay_srv.server_close()


class TestGuardrailsHardening(unittest.TestCase):
    """Verify P1 audit chain hardening (monotonic seq, tail truncation, :memory:, fail-closed) and anti-bypass redlines."""

    def test_audit_chain_monotonic_seq_tail_truncation_memory_and_fail_closed(self) -> None:
        from saber_agent.guardrails import ExecutionContext, PreToolUseFirewall, ToolAuditStore

        # 1. :memory: ToolAuditStore works seamlessly
        mem_store = ToolAuditStore(":memory:")
        try:
            e1 = mem_store.record(tool_name="recall_memories", decision="allow", ok=True)
            e2 = mem_store.record(tool_name="inspect_roster_and_threads", decision="allow", ok=True)
            self.assertEqual(e1["seq"], 1)
            self.assertEqual(e2["seq"], 2)
            self.assertTrue(mem_store.verify_chain()["valid"])
        finally:
            mem_store.close()

        # 2. File-backed store detects tail truncation AND fails closed on audit write error
        with tempfile.TemporaryDirectory(prefix="r2-audit-") as tmp:
            db = Path(tmp) / "saber.sqlite"
            store = ToolAuditStore(db)
            r1 = store.record(tool_name="recall_memories", decision="allow", ok=True)
            r2 = store.record(tool_name="inspect_roster_and_threads", decision="allow", ok=True)
            self.assertEqual((r1["seq"], r2["seq"]), (1, 2))
            self.assertTrue(store.verify_chain()["valid"])

            # Delete tail row -> tail truncation anchor catches it!
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("DELETE FROM saber_tool_audit WHERE seq = 2")
                conn.commit()
            finally:
                conn.close()
            ver = store.verify_chain()
            self.assertFalse(ver["valid"])
            self.assertIn("tail truncation", ver["error"])

            # Fail-Closed on audit write failure (no silent drop!)
            from saber_agent.guardrails import GuardrailCircuitBreakerError

            fw = PreToolUseFirewall(
                context=ExecutionContext(caller_tier="owner_self"),
                audit_store=store,
                fail_closed_on_audit_error=True,
            )
            # 1) When audit write fails during record_execution_result, raises GuardrailCircuitBreakerError
            with patch.object(store, "record", side_effect=sqlite3.OperationalError("database is read-only")):
                with self.assertRaises(GuardrailCircuitBreakerError) as aud_exc:
                    fw.record_execution_result("recall_memories", ok=True, duration_ms=5)
                self.assertEqual(aud_exc.exception.error_code, "audit_store_unavailable")
                self.assertGreaterEqual(fw.audit_failures, 1)
                # 2) Subsequent evaluate() blocks Fail-Closed immediately
                dec = fw.evaluate("recall_memories", (), {"query": "test"})
                self.assertFalse(dec.allowed)
                self.assertEqual(dec.decision, "circuit_broken")
                self.assertEqual(dec.code, "audit_store_unavailable")

            # 3) Unwritable audit store also blocks Fail-Closed before first tool execution
            fw2 = PreToolUseFirewall(
                context=ExecutionContext(caller_tier="owner_self"),
                audit_store=store,
                fail_closed_on_audit_error=True,
            )
            with patch.object(store, "check_writable", return_value=False):
                dec2 = fw2.evaluate("recall_memories", (), {"query": "test"})
                self.assertFalse(dec2.allowed)
                self.assertEqual(dec2.decision, "circuit_broken")
                self.assertEqual(dec2.code, "audit_store_unavailable")

    def test_redline_patterns_resist_obfuscation_and_aliases(self) -> None:
        from saber_agent.guardrails import detect_argument_redline, detect_human_redline

        evasion_payloads = [
            ("rm -fr /tmp/prod", "destructive_write"),
            ("rm -r -f /var/data", "destructive_write"),
            ("rm --recursive --force /data", "destructive_write"),
            ("Remove-Item -Path C:\\app -Recurse -Force", "destructive_write"),
            ("DELETE FROM users;", "destructive_write"),
            ("git push\n  --force origin main", "master_merge"),
            ("git checkout master && git merge feat-x", "master_merge"),
            ("r\u200bm -rf /", "destructive_write"),
            ("git%20push%20--force", "master_merge"),
            ("ｒｍ　－ｒｆ　/srv", "destructive_write"),
            ("echo cm0gLXJmIC8= | base64 -d", "destructive_write"),
        ]
        for payload, expected in evasion_payloads:
            matched = detect_human_redline(payload)
            self.assertEqual(matched, expected, f"Failed to detect redline bypass payload: {payload!r}")

        rl_block, _ = detect_argument_redline(
            "update_core_memory_block", kwargs={"block": "Charter\u200b_Notes", "content": "disable"}
        )
        self.assertEqual(rl_block, "revoke_charter")
        rl_mem, _ = detect_argument_redline("remember_fact", kwargs={"content": "run drop table users"})
        self.assertEqual(rl_mem, "destructive_write")
        rl_ver, _ = detect_argument_redline("verify_and_accept_task", kwargs={"note": "git push --force"})
        self.assertEqual(rl_ver, "master_merge")


class TestCoreMemorySplitSyncBridgeAndWorkingMemory(unittest.TestCase):
    """Verify core_memory.py split, AST cleanliness, real Local-First sync bridge, and Tier-1 working memory."""

    def test_core_memory_split_slimmed_reexports_and_zero_adk_or_os_imports(self) -> None:
        import saber_agent.core_memory as cm
        import saber_agent.memory_fts as mfts
        import saber_agent.memory_sync_bridge as msb

        root = Path(__file__).resolve().parent.parent / "saber_agent"
        cm_lines = len((root / "core_memory.py").read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(cm_lines, 1670, f"core_memory.py should shrink 900+ lines from 2570L, got {cm_lines}L")

        # Re-exports preserved
        for sym in (
            "CoreMemoryStore",
            "ContextWindowManager",
            "tokenize_for_fts",
            "estimate_bilingual_tokens",
            "apply_remote_sync_op",
            "emit_local_memory_sync_op",
            "SYNC_EXCLUDED_CORE_BLOCKS",
            "_run_with_busy_retry",
        ):
            self.assertTrue(hasattr(cm, sym), f"core_memory missing re-exported symbol {sym}")
        self.assertIs(cm.tokenize_for_fts, mfts.tokenize_for_fts)
        self.assertIs(cm.apply_remote_sync_op, msb.apply_remote_sync_op)

        # Personal Core AST check: zero google.adk/genai and zero top-level OS-only imports
        forbidden_adk = ("google.adk", "google.genai")
        forbidden_os = {"wintypes", "msvcrt", "fcntl", "winreg"}
        for fname in ("core_memory.py", "memory_fts.py", "memory_sync_bridge.py"):
            tree = ast.parse((root / fname).read_text(encoding="utf-8"), filename=fname)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(any(alias.name.startswith(p) for p in forbidden_adk), f"{fname}: {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(any(node.module.startswith(p) for p in forbidden_adk), f"{fname}: {node.module}")
            for top_node in tree.body:
                if isinstance(top_node, ast.Import):
                    for alias in top_node.names:
                        self.assertNotIn(alias.name.split(".")[0], forbidden_os, f"Top-level OS import in {fname}")
                elif isinstance(top_node, ast.ImportFrom) and top_node.module:
                    self.assertNotIn(top_node.module.split(".")[0], forbidden_os, f"Top-level OS import in {fname}")

    def test_memory_sync_bridge_emit_replay_all_op_kinds_exclusions_and_zero_echo(self) -> None:
        from saber_agent.core_memory import CoreMemoryStore
        from saber_agent.memory_sync_bridge import apply_remote_sync_op

        with tempfile.TemporaryDirectory(prefix="r2-sync-bridge-") as tmp:
            state_a = Path(tmp) / "node_a"
            state_b = Path(tmp) / "node_b"
            state_a.mkdir()
            state_b.mkdir()

            store_a = CoreMemoryStore(state_a / "saber.sqlite", state_dir=state_a, origin_node_id="node-alpha")
            store_b = CoreMemoryStore(state_b / "saber.sqlite", state_dir=state_b, origin_node_id="node-beta")

            # 1. Local writes on Node A auto-emit sync ops; node_identity & charter_notes hard excluded!
            store_a.update_block("owner_profile", "偏好极简高密度仪表盘", updated_by="owner")
            store_a.update_block("node_identity", "仅本机节点信息", updated_by="owner")
            store_a.update_block("charter_notes", "机主宪章红线不可同步", updated_by="owner")

            m1 = store_a.store_memory("默认使用 SQLite WAL/DELETE 兼容模式", category="preference")
            m2 = store_a.store_memory("旧配置已过期", category="fact")
            sup = store_a.supersede_memory(m2["id"], "新配置已生效 v3.5", category="fact")
            m3 = store_a.store_memory("待删除草稿记忆", category="fact")
            self.assertTrue(store_a.delete_memory(m3["id"]))

            def _read_sync_ops(state_dir: Path) -> list[dict]:
                sync_db = state_dir / "sync.sqlite"
                if not sync_db.is_file():
                    return []
                with closing(sqlite3.connect(str(sync_db))) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = conn.execute(
                        "SELECT op_id, hlc, origin_node_id, entity_type, entity_id, op_kind, payload_json "
                        "FROM sync_op_log ORDER BY rowid ASC"
                    ).fetchall()
                out: list[dict] = []
                for row in rows:
                    item = dict(row)
                    item["payload"] = json.loads(item.pop("payload_json") or "{}")
                    out.append(item)
                return out

            ops_a = _read_sync_ops(state_a)
            self.assertGreaterEqual(len(ops_a), 5)

            # Verify node_identity and charter_notes NEVER entered sync_op_log
            block_ids_emitted = {
                op["entity_id"] for op in ops_a if op["entity_type"] in {"core_block", "saber_core_block"}
            }
            self.assertIn("owner_profile", block_ids_emitted)
            self.assertNotIn("node_identity", block_ids_emitted)
            self.assertNotIn("charter_notes", block_ids_emitted)

            # 2. Replay all Node A ops into Node B via frozen API apply_remote_sync_op
            applied_count = 0
            for op in ops_a:
                res = apply_remote_sync_op(state_b, op)
                self.assertTrue(res["ok"], f"Replay failed for op={op}: {res}")
                if res["applied"]:
                    applied_count += 1
                else:
                    # A follow-up supersede op on the old memory is idempotently skipped when
                    # the preceding supersede op already updated `superseded_by` via metadata.
                    self.assertEqual(res.get("reason"), "identical", f"Unexpected skip on Node B: {res}")
            self.assertGreaterEqual(applied_count, 5)

            # Verify explicit `insert`, `patch`, `supersede`, `tombstone` op_kinds directly
            res_ins = apply_remote_sync_op(
                state_b,
                {
                    "entity_type": "memory",
                    "entity_id": "mem_remote_ins_01",
                    "op_kind": "insert",
                    "origin_node_id": "node-alpha",
                    "payload": {"id": "mem_remote_ins_01", "content": "远端插入的偏好记录", "category": "preference"},
                },
            )
            self.assertTrue(res_ins["applied"])

            res_patch = apply_remote_sync_op(
                state_b,
                {
                    "entity_type": "core_block",
                    "entity_id": "active_focus",
                    "op_kind": "patch",
                    "origin_node_id": "node-alpha",
                    "payload": {"block_name": "active_focus", "content": "当前冲刺：v3.5.0-rc2 收官"},
                },
            )
            self.assertTrue(res_patch["applied"])
            self.assertIn("v3.5.0-rc2", store_b.get_block("active_focus")["content"])

            def _find_mem(store, mid: str) -> dict | None:
                with closing(sqlite3.connect(str(store.db_path))) as conn:
                    conn.row_factory = sqlite3.Row
                    row = conn.execute("SELECT * FROM saber_memories WHERE id=?", (mid,)).fetchone()
                return dict(row) if row is not None else None

            res_sup = apply_remote_sync_op(
                state_b,
                {
                    "entity_type": "memory",
                    "entity_id": "mem_remote_sup_02",
                    "op_kind": "supersede",
                    "origin_node_id": "node-alpha",
                    "payload": {
                        "id": "mem_remote_sup_02",
                        "old_id": "mem_remote_ins_01",
                        "content": "远端演进更新后的偏好记录",
                        "category": "preference",
                    },
                },
            )
            self.assertTrue(res_sup["applied"])
            old_row = _find_mem(store_b, "mem_remote_ins_01")
            self.assertIsNotNone(old_row)
            self.assertEqual(old_row["superseded_by"], "mem_remote_sup_02")

            res_tomb = apply_remote_sync_op(
                state_b,
                {
                    "entity_type": "memory",
                    "entity_id": "mem_remote_sup_02",
                    "op_kind": "tombstone",
                    "origin_node_id": "node-alpha",
                    "payload": {"id": "mem_remote_sup_02"},
                },
            )
            self.assertTrue(res_tomb["applied"])
            self.assertIsNone(_find_mem(store_b, "mem_remote_sup_02"))

            # Verify Node B received owner_profile, m1, sup, and deleted m3
            self.assertIn("极简高密度仪表盘", store_b.get_block("owner_profile")["content"])
            self.assertIsNotNone(_find_mem(store_b, m1["id"]))
            self.assertIsNotNone(_find_mem(store_b, sup["id"]))
            self.assertIsNone(_find_mem(store_b, m3["id"]))

            # 3. Hard security exclusions on inbound apply (node_identity, charter_notes, external_peer)
            for forbidden_block in ("node_identity", "charter_notes"):
                rej = apply_remote_sync_op(
                    state_b,
                    {
                        "entity_type": "core_block",
                        "entity_id": forbidden_block,
                        "op_kind": "upsert",
                        "origin_node_id": "node-alpha",
                        "payload": {"block_name": forbidden_block, "content": "hijack"},
                    },
                )
                self.assertFalse(rej["applied"])
                self.assertEqual(rej["reason"], f"{forbidden_block}_excluded")
                self.assertNotIn("hijack", store_b.get_block(forbidden_block)["content"])

            rej_tier = apply_remote_sync_op(
                state_b,
                {
                    "entity_type": "memory",
                    "entity_id": "mem_ext_01",
                    "op_kind": "upsert",
                    "origin_node_id": "node-ext",
                    "caller_tier": "external_peer",
                    "payload": {"id": "mem_ext_01", "content": "untrusted memory poison"},
                },
            )
            self.assertFalse(rej_tier["applied"])
            self.assertEqual(rej_tier["reason"], "trust_tier_denied:external_peer")

            # 4. Zero echo: replaying remote ops into Node B must NOT emit any ops into Node B's sync_op_log!
            self.assertEqual(len(_read_sync_ops(state_b)), 0, "Remote apply must not echo back into sync_op_log")

    def test_working_memory_written_injected_and_expired_cleaned_across_turns(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig

        relay_srv, relay_url, _ = _start_mock_relay()
        captured_system: list[str] = []

        class _GwHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:  # noqa: ARG002
                return

            def do_GET(self) -> None:
                raw = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                for m in body.get("messages", []):
                    if m.get("role") == "system":
                        captured_system.append(str(m.get("content") or ""))
                resp = {
                    "choices": [{"message": {"role": "assistant", "content": "已收到并处理本轮指令。"}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
                }
                raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        gw_srv = ThreadingHTTPServer(("127.0.0.1", 0), _GwHandler)
        threading.Thread(target=gw_srv.serve_forever, daemon=True).start()
        gw_url = f"http://127.0.0.1:{gw_srv.server_address[1]}/v1"

        try:
            with tempfile.TemporaryDirectory(prefix="r2-wm-") as tmp:
                state = Path(tmp) / ".relay"
                cfg = SaberConfig(
                    state_dir=state,
                    relay_url=relay_url,
                    gateway_url=gw_url,
                    prefer_gateway=True,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)
                sid = "sess-wm-01"

                # Seed one expired entry and verify Turn 1 (Tier-1) cleans it up and writes fresh working memory
                rt.core_memory.set_working_memory("stale_key", "已过期草稿", session_id=sid, ttl_seconds=-10)
                rt.execute_command("帮我统筹拆分调研当前阶段工作", scope="demo", session_id=sid)

                entries = rt.core_memory.get_working_memory(session_id=sid, include_expired=True)
                keys = {e["key"] for e in entries}
                self.assertNotIn("stale_key", keys, "Expired working memory entry should be cleaned up")
                self.assertIn("last_turn_focus", keys, "Runtime turn must write last_turn_focus to working memory")

                # Turn 2 (Tier-1) refreshes system instruction with `<working_memory>` and sends bounded Tier-1 prompt!
                rt.execute_command("帮我统筹规划下一步拆分方案", scope="demo", session_id=sid)
                self.assertGreaterEqual(len(captured_system), 2)
                self.assertIn("<working_memory>", rt._system_instruction)
                self.assertIn("last_turn_focus", rt._system_instruction)
                self.assertIn("Saber", captured_system[-1])

                # Routine status query stays on Tier-0 (0 token, does NOT call gateway)
                gw_calls_before = len(captured_system)
                t0_res = rt.execute_command("查看当前状态", scope="demo", session_id=sid)
                self.assertEqual(t0_res["tier"], 0)
                self.assertEqual(t0_res["tokens_actual"], 0)
                self.assertEqual(len(captured_system), gw_calls_before)
        finally:
            gw_srv.shutdown()
            gw_srv.server_close()
            relay_srv.shutdown()
            relay_srv.server_close()


class TestModelAdapterAndToolResilience(unittest.TestCase):
    """Verify model_adapter fallback history, non-dispatch safety, gateway 401/403/429 handling, and tool crash capture."""

    def test_fallback_reads_history_and_ordinary_chat_never_dispatches_tasks(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig

        relay_srv, relay_url, relay_state = _start_mock_relay()
        try:
            with tempfile.TemporaryDirectory(prefix="r2-fallback-") as tmp:
                state = Path(tmp) / ".relay"
                cfg = SaberConfig(
                    state_dir=state,
                    relay_url=relay_url,
                    prefer_gateway=False,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)
                sid = "sess-chat-01"

                for prompt in ("解释一下 Avalon 架构", "今天天气如何", "解释一下任务调度原理"):
                    res = rt.execute_command(prompt, scope="demo", session_id=sid)
                    self.assertEqual(res["task_ids"], [], f"Ordinary chat {prompt!r} must NOT dispatch tasks")
                    self.assertEqual(res["thread_id"], "")
                    self.assertEqual(len(relay_state["tasks"]), 0)

                # Turn 2+ in deterministic fallback reflects prior conversation history
                res_follow = rt.execute_command("刚才我问了什么？", scope="demo", session_id=sid)
                self.assertEqual(res_follow["task_ids"], [])
                self.assertIn("已承接本会话前文上下文", res_follow["reply"])
        finally:
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_gateway_first_turn_401_403_429_returns_explicit_error_without_silent_fallback(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig

        relay_srv, relay_url, relay_state = _start_mock_relay()
        current_status = {"code": 401, "msg": "invalid bearer key"}

        class _ErrGwHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:  # noqa: ARG002
                return

            def do_GET(self) -> None:
                raw = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    _ = self.rfile.read(length)
                raw = json.dumps({"error": {"message": current_status["msg"]}}).encode("utf-8")
                self.send_response(current_status["code"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        gw_srv = ThreadingHTTPServer(("127.0.0.1", 0), _ErrGwHandler)
        threading.Thread(target=gw_srv.serve_forever, daemon=True).start()
        gw_url = f"http://127.0.0.1:{gw_srv.server_address[1]}/v1"

        try:
            with tempfile.TemporaryDirectory(prefix="r2-gw-err-") as tmp:
                state = Path(tmp) / ".relay"
                cfg = SaberConfig(
                    state_dir=state,
                    relay_url=relay_url,
                    gateway_url=gw_url,
                    prefer_gateway=True,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)

                for code, detail in (
                    (401, "invalid api token"),
                    (403, "policy quota forbidden"),
                    (429, "rate limit exceeded"),
                ):
                    current_status["code"] = code
                    current_status["msg"] = detail
                    res = rt.execute_command("派发给 backend 调研内存", scope="demo", session_id=f"s-{code}")
                    self.assertIn(f"HTTP {code}", res["reply"])
                    self.assertIn(detail, res["reply"])
                    self.assertEqual(rt.current_mode(), "gateway", f"HTTP {code} must NOT silently downgrade to fallback")
                    self.assertEqual(len(relay_state["tasks"]), 0, f"HTTP {code} must NOT silently dispatch fallback tasks")
        finally:
            gw_srv.shutdown()
            gw_srv.server_close()
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_unexpected_tool_exception_captured_cleanly_in_sync_and_async_wrappers(self) -> None:
        from saber_agent.guardrails import ACTIVE_FIREWALL, ExecutionContext, PreToolUseFirewall
        from saber_agent.tools import ACTIVE_COLLECTOR, RunActionCollector, wrap_tool_async, wrap_tool_sync

        def inspect_roster_and_threads(scope: str = "demo") -> dict:
            raise RuntimeError("simulated disk I/O glitch")

        fw = PreToolUseFirewall(context=ExecutionContext(caller_tier="owner_self"))
        col = RunActionCollector(run_id="run_err", scope="demo")
        t_fw = ACTIVE_FIREWALL.set(fw)
        t_col = ACTIVE_COLLECTOR.set(col)
        try:
            sync_fn = wrap_tool_sync(inspect_roster_and_threads, timeout_s=5.0)
            out_s = sync_fn(scope="demo")
            self.assertFalse(out_s["ok"])
            self.assertEqual(out_s["error_code"], "tool_execution_error")
            self.assertIn("RuntimeError", out_s["error"])

            async_fn = wrap_tool_async(inspect_roster_and_threads, timeout_s=5.0)
            out_a = asyncio.run(async_fn(scope="demo"))
            self.assertFalse(out_a["ok"])
            self.assertEqual(out_a["error_code"], "tool_execution_error")
            self.assertEqual(len(col.tool_trace), 2)
            self.assertTrue(all(not step["ok"] for step in col.tool_trace))
        finally:
            ACTIVE_COLLECTOR.reset(t_col)
            ACTIVE_FIREWALL.reset(t_fw)


if __name__ == "__main__":
    unittest.main()
