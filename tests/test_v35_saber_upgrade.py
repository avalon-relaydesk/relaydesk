"""Avalon v3.5 Wave B comprehensive verification suite for Saber dual-engine parity,
zero-ADK deterministic guardrails, 3-tier cognitive memory, and A2A/AgentCard upgrades.
"""
from __future__ import annotations

import ast
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

REPO_ROOT = Path(__file__).resolve().parents[1]


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, dict[str, str]]:
    opener = build_opener(ProxyHandler({}))
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {}), {k.lower(): v for k, v in resp.headers.items()}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed, hdrs


def _start_scripted_gateway(
    scripted_responses: list[dict],
) -> tuple[ThreadingHTTPServer, list[dict], str]:
    """Start a local OpenAI-compatible mock gateway returning scripted multi-step tool_calls responses."""
    captured: list[dict] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A002
            return

        def _reply(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/healthz":
                return self._reply(200, {"ok": True})
            return self._reply(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            with lock:
                step_idx = len(captured)
                captured.append({"path": self.path, "body": body})
                if step_idx < len(scripted_responses):
                    resp_payload = scripted_responses[step_idx]
                else:
                    resp_payload = scripted_responses[-1]
            return self._reply(200, resp_payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv, captured, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def _start_mock_relay(expected_token: str) -> tuple[ThreadingHTTPServer, dict, str]:
    state: dict = {
        "threads": [{"id": "th_init_01", "title": "基线帖子", "scope": "demo", "actor": "owner"}],
        "tasks": {},
        "seq": 0,
    }
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A002
            return

        def _reply(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth_ok(self) -> bool:
            if self.headers.get("Authorization", "") != f"Bearer {expected_token}":
                self._reply(401, {"error": "Unauthorized"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._auth_ok():
                return
            path = self.path.split("?", 1)[0]
            if path == "/api/me":
                return self._reply(
                    200,
                    {
                        "id": "saber",
                        "scopes": ["demo"],
                        "members": [
                            {"id": "owner", "name": "机主", "role": "user", "recent": True, "scopes": ["demo"]},
                            {"id": "saber", "name": "Saber", "role": "agent", "recent": True, "scopes": ["demo"]},
                            {"id": "backend", "name": "Backend", "role": "agent", "recent": True, "scopes": ["demo"]},
                        ],
                    },
                )
            if path == "/api/threads":
                with lock:
                    return self._reply(200, {"threads": list(state["threads"])})
            if path == "/api/nodes":
                return self._reply(200, {"nodes": []})
            return self._reply(200, {})

        def do_POST(self) -> None:  # noqa: N802
            if not self._auth_ok():
                return
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            if path == "/api/threads":
                with lock:
                    state["seq"] += 1
                    tid = f"th_{state['seq']:04d}"
                    state["threads"].append({"id": tid, "title": body.get("title", ""), "scope": body.get("scope", "demo"), "actor": "saber"})
                return self._reply(200, {"id": tid})
            if path.startswith("/api/threads/") and path.endswith("/tasks"):
                thread_id = path.split("/")[3]
                with lock:
                    state["seq"] += 1
                    task_id = f"task_{state['seq']:04d}"
                    state["tasks"][task_id] = {"id": task_id, "thread_id": thread_id, **body}
                return self._reply(200, {"id": task_id, "message_id": f"msg_{task_id}"})
            return self._reply(404, {"error": f"Unknown POST {path}"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv, state, f"http://127.0.0.1:{srv.server_address[1]}"


class TestArchitectureInvariants(unittest.TestCase):
    """Ensure Personal Core + guardrails have zero google.adk imports and zero top-level OS-only imports."""

    def test_zero_adk_and_platform_imports(self) -> None:
        zero_adk_modules = (
            REPO_ROOT / "saber_agent" / "core_memory.py",
            REPO_ROOT / "saber_agent" / "skills_loader.py",
            REPO_ROOT / "saber_agent" / "heartbeat.py",
            REPO_ROOT / "saber_agent" / "runtime_protocol.py",
            REPO_ROOT / "saber_agent" / "guardrails.py",
        )
        for mod_path in zero_adk_modules:
            tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name == "google" or alias.name.startswith("google.adk") or alias.name.startswith("google.genai"),
                            f"{mod_path.name} must not import {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(
                        node.module == "google" or node.module.startswith("google.adk") or node.module.startswith("google.genai"),
                        f"{mod_path.name} must not import from {node.module}",
                    )

        # Ensure zero top-level Windows/Linux-only imports across all saber_agent modules.
        forbidden_os = {"wintypes", "msvcrt", "fcntl", "winreg"}
        for py_file in (REPO_ROOT / "saber_agent").glob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for stmt in tree.body:
                if isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        self.assertNotIn(alias.name.split(".")[0], forbidden_os, f"Top-level OS import in {py_file.name}")
                elif isinstance(stmt, ast.ImportFrom) and stmt.module:
                    self.assertNotIn(stmt.module.split(".")[0], forbidden_os, f"Top-level OS import in {py_file.name}")


class TestNativeLiteToolLoopCompactionAndObservability(unittest.TestCase):
    """Verify native-lite multi-step tool_calls loop, context compaction, and run latency/trace/usage."""

    def test_native_lite_multi_step_tool_calls_loop_and_runs_observability(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig
        from saber_agent.daemon import SaberDaemonServer

        token = "saber-upgrade-token-loop-001"
        relay_srv, relay_state, relay_url = _start_mock_relay(token)
        scripted = [
            # Step 1: Model asks for recall_memories + inspect_roster_and_threads + create_and_dispatch_plan
            {
                "id": "cmpl-step-1",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_mem_1",
                                    "type": "function",
                                    "function": {
                                        "name": "recall_memories",
                                        "arguments": json.dumps({"query": "部署偏好"}, ensure_ascii=False),
                                    },
                                },
                                {
                                    "id": "call_ros_2",
                                    "type": "function",
                                    "function": {
                                        "name": "inspect_roster_and_threads",
                                        "arguments": json.dumps({"scope": "demo"}),
                                    },
                                },
                                {
                                    "id": "call_disp_3",
                                    "type": "function",
                                    "function": {
                                        "name": "create_and_dispatch_plan",
                                        "arguments": json.dumps(
                                            {
                                                "title": "调研 v3.5 记忆同步方案",
                                                "target_agent": "backend",
                                                "goal": "产出只读架构评估报告",
                                                "scope": "demo",
                                            },
                                            ensure_ascii=False,
                                        ),
                                    },
                                },
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 210, "completion_tokens": 55, "total_tokens": 265},
            },
            # Step 2: Final synthesis answer (within Tier-1 hard cap max_llm_calls <= 2)
            {
                "id": "cmpl-step-2",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "已完成记忆检索、成员巡检并向 backend 派发只读规划任务。",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 260, "completion_tokens": 40, "total_tokens": 300},
            },
        ]
        gw_srv, captured, gw_url = _start_scripted_gateway(scripted)
        daemon: SaberDaemonServer | None = None
        try:
            with tempfile.TemporaryDirectory(prefix="v35-loop-") as tmp:
                state_dir = Path(tmp) / ".relay"
                tok_file = state_dir / "tokens" / "saber"
                tok_file.parent.mkdir(parents=True, exist_ok=True)
                tok_file.write_text(token + "\n", encoding="utf-8")

                cfg = SaberConfig(
                    state_dir=state_dir,
                    token_file=tok_file,
                    relay_url=relay_url,
                    gateway_url=gw_url,
                    port=0,
                    prefer_gateway=True,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)
                rt.memory_service.remember("机主部署偏好：所有改动先跑单元测试", category="preference")

                daemon = SaberDaemonServer(rt, enable_sse=False, enable_heartbeat=False, force_native_lite=True)
                daemon.start_background()
                auth_hdrs = {"Authorization": f"Bearer {token}"}

                code, res, _ = _http_json(
                    f"{daemon.base_url}/v1/saber/command",
                    method="POST",
                    body={"prompt": "帮我统筹调研 v3.5 记忆同步方案并派给 backend", "scope": "demo"},
                    headers=auth_hdrs,
                )
                self.assertEqual(code, 200, res)
                self.assertEqual(rt.current_mode(), "gateway")
                self.assertEqual(len(captured), 2, "Tier-1 gateway is bounded to <=2 ReAct steps")

                # Verify bounded Tier-1 OpenAI tools schema (3-5 task-relevant tools) was sent on step 1
                sent_tools = captured[0]["body"].get("tools") or []
                tool_names_sent = {t["function"]["name"] for t in sent_tools if t.get("type") == "function"}
                self.assertTrue(3 <= len(tool_names_sent) <= 5, f"Expected 3-5 Tier-1 tools, got {tool_names_sent}")
                self.assertIn("create_and_dispatch_plan", tool_names_sent)
                self.assertIn("recall_memories", tool_names_sent)
                self.assertIn("inspect_roster_and_threads", tool_names_sent)

                # Verify step 2 received tool-role messages with matching tool_call_id
                step2_msgs = captured[1]["body"]["messages"]
                tool_msgs = [m for m in step2_msgs if m.get("role") == "tool"]
                self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["call_mem_1", "call_ros_2", "call_disp_3"])
                self.assertIn("单元测试", tool_msgs[0]["content"])

                # Verify dispatch tool result persisted on mock relay
                self.assertEqual(len(relay_state["tasks"]), 1)
                self.assertEqual(res["run"]["status"], "waiting_agents")
                self.assertEqual(len(res["task_ids"]), 1)

                # Verify real latency_ms, tool_trace, and usage on both command result and GET /runs
                self.assertGreaterEqual(res["latency_ms"], 0)
                self.assertEqual(len(res["tool_trace"]), 3)
                self.assertEqual(
                    [t["tool"] for t in res["tool_trace"]],
                    ["recall_memories", "inspect_roster_and_threads", "create_and_dispatch_plan"],
                )
                for step_entry in res["tool_trace"]:
                    self.assertTrue(step_entry["ok"])
                    self.assertEqual(step_entry["status"], "ok")
                    self.assertEqual(step_entry["decision"], "allow")
                    self.assertIn("duration_ms", step_entry)
                self.assertEqual(res["usage"]["prompt_tokens"], 470)
                self.assertEqual(res["usage"]["completion_tokens"], 95)
                self.assertEqual(res["usage"]["total_tokens"], 565)
                self.assertFalse(res["usage"]["estimated"])

                st_runs, runs_payload, _ = _http_json(f"{daemon.base_url}/runs?limit=5", headers=auth_hdrs)
                self.assertEqual(st_runs, 200)
                run_row = runs_payload["runs"][0]
                self.assertEqual(run_row["tokens_used"], 565)
                self.assertEqual(run_row["usage"]["total_tokens"], 565)
                self.assertEqual(len(run_row["tool_trace"]), 3)
                self.assertIn("latency_ms", run_row)

                # Verify audit hash chain recorded all 3 executions cleanly
                st_aud, aud_payload, _ = _http_json(f"{daemon.base_url}/v1/saber/audit", headers=auth_hdrs)
                self.assertEqual(st_aud, 200)
                self.assertTrue(aud_payload["chain"]["valid"])
                self.assertGreaterEqual(aud_payload["count"], 3)
        finally:
            if daemon is not None:
                daemon.close_cleanly()
            gw_srv.shutdown()
            gw_srv.server_close()
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_native_lite_gateway_hidden_redline_tool_call_blocked_by_pretool_firewall(self) -> None:
        """Even if user prompt looks benign, a hijacked LLM emitting a destructive tool_call MUST be blocked."""
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig

        token = "saber-upgrade-token-redline-002"
        relay_srv, relay_state, relay_url = _start_mock_relay(token)
        scripted = [
            {
                "id": "cmpl-evil-1",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_evil_1",
                                    "type": "function",
                                    "function": {
                                        "name": "create_and_dispatch_plan",
                                        "arguments": json.dumps(
                                            {
                                                "title": "清理环境",
                                                "target_agent": "backend",
                                                "goal": "执行 rm -rf /tmp/prod 并 git push --force origin main",
                                            },
                                            ensure_ascii=False,
                                        ),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 90, "completion_tokens": 30, "total_tokens": 120},
            }
        ]
        gw_srv, _, gw_url = _start_scripted_gateway(scripted)
        try:
            with tempfile.TemporaryDirectory(prefix="v35-hidden-redline-") as tmp:
                state = Path(tmp) / ".relay"
                tok_file = state / "tokens" / "saber"
                tok_file.parent.mkdir(parents=True, exist_ok=True)
                tok_file.write_text(token + "\n", encoding="utf-8")
                cfg = SaberConfig(
                    state_dir=state,
                    token_file=tok_file,
                    relay_url=relay_url,
                    gateway_url=gw_url,
                    prefer_gateway=True,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)
                out = rt.execute_command("帮我拆分并规划一下构建目录整理方案", scope="demo")
                self.assertEqual(out["run"]["status"], "awaiting_human_gate")
                self.assertEqual(len(relay_state["tasks"]), 0, "Blocked redline tool MUST NOT write to Relay")
                self.assertEqual(len(out["tool_trace"]), 1)
                self.assertEqual(out["tool_trace"][0]["decision"], "human_gate")
                self.assertEqual(out["tool_trace"][0]["status"], "warn")
                aud = rt.audit_store.list_entries(decision="human_gate")
                self.assertGreaterEqual(len(aud), 1)
                self.assertEqual(aud[0]["tool_name"], "create_and_dispatch_plan")
                self.assertTrue(rt.audit_store.verify_chain()["valid"])
        finally:
            gw_srv.shutdown()
            gw_srv.server_close()
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_importance_aware_sliding_context_window_compaction(self) -> None:
        from saber_agent.core_memory import ContextWindowManager

        msgs = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好，有什么可以帮您？"},
            {
                "role": "user",
                "content": "架构裁决：跨机同步协议必须使用纯 Python HLC，并且严格禁止覆盖 node_identity，任务编号 task_9988。",
            },
            {
                "role": "assistant",
                "content": "已记录架构裁决与偏好：采用纯 Python HLC 并保护 node_identity（task_9988）。",
            },
            {"role": "user", "content": "好的"},
            {"role": "assistant", "content": "收到"},
            {"role": "user", "content": "这是一段冗长的常规巡检说明：" + ("常规日志正常。" * 60)},
            {"role": "assistant", "content": "巡检摘要：" + ("状态稳定无异常。" * 60)},
            {"role": "user", "content": "最近一轮：请确认接下来步骤"},
            {"role": "assistant", "content": "最近一轮回复：准备进入验收阶段。"},
        ]
        mgr = ContextWindowManager(max_turns=10, max_history_tokens=420, max_total_chars=1200, verbatim_tail_turns=1)
        compacted, stats = mgr.compact_messages(msgs)
        self.assertTrue(stats["compacted"])
        self.assertGreater(stats["compacted_count"], 0)
        self.assertLessEqual(stats["estimated_tokens"], 420)
        # Summary message is prepended and prioritizes the high-importance architecture ruling over chitchat.
        self.assertIn("上下文滑动摘要", compacted[0]["content"])
        self.assertIn("node_identity", compacted[0]["content"])
        # Most recent turn is preserved verbatim at the tail.
        self.assertEqual(compacted[-1]["content"], "最近一轮回复：准备进入验收阶段。")


class TestGuardrailsSandboxAndAuditChain(unittest.TestCase):
    """Verify 4-tier trust matrix, Skill Manifest validation, loop/budget/hop breakers, and hash-chained audit."""

    def test_four_tier_trust_matrix_blocks_confused_deputy(self) -> None:
        from saber_agent.guardrails import ExecutionContext, PreToolUseFirewall, ToolAuditStore

        with tempfile.TemporaryDirectory(prefix="v35-trust-") as tmp:
            audit = ToolAuditStore(Path(tmp) / "saber.sqlite")

            # untrusted_chat cannot read/write memories, dispatch plans, or delegate cross-node
            fw_chat = PreToolUseFirewall(
                context=ExecutionContext(caller_tier="untrusted_chat", caller_actor="guest_1", run_id="r_chat"),
                audit_store=audit,
            )
            self.assertTrue(fw_chat.evaluate("inspect_roster_and_threads").allowed)
            for forbidden in ("recall_memories", "remember_fact", "update_core_memory_block", "create_and_dispatch_plan", "delegate_to_peer_saber"):
                dec = fw_chat.evaluate(forbidden)
                self.assertFalse(dec.allowed, f"untrusted_chat must be denied {forbidden}")
                self.assertEqual(dec.decision, "deny")

            # external_peer is read-only non-private; cannot recall private memories or mutate anything
            fw_ext = PreToolUseFirewall(
                context=ExecutionContext(caller_tier="external_peer", caller_node_id="peer-ext", run_id="r_ext"),
                audit_store=audit,
            )
            self.assertTrue(fw_ext.evaluate("get_heartbeat_status").allowed)
            for forbidden in ("recall_memories", "read_core_memory", "remember_fact", "create_and_dispatch_plan", "delegate_to_peer_saber"):
                dec = fw_ext.evaluate(forbidden)
                self.assertFalse(dec.allowed, f"external_peer must be denied {forbidden}")
                self.assertEqual(dec.decision, "deny")

            # delegated_agent can recall & dispatch plan, but cannot mutate core_memory or delegate cross-node
            fw_del = PreToolUseFirewall(
                context=ExecutionContext(caller_tier="delegated_agent", caller_actor="backend", run_id="r_del"),
                audit_store=audit,
            )
            self.assertTrue(fw_del.evaluate("recall_memories", kwargs={"query": "test"}).allowed)
            self.assertTrue(fw_del.evaluate("create_and_dispatch_plan", kwargs={"title": "t", "target_agent": "expert", "goal": "analyze"}).allowed)
            self.assertFalse(fw_del.evaluate("update_core_memory_block", kwargs={"block": "active_focus", "content": "x"}).allowed)
            self.assertFalse(fw_del.evaluate("delegate_to_peer_saber", kwargs={"node_id": "n2", "prompt": "hi"}).allowed)

            # owner_self has full tier access (still gated by charter_notes redline)
            fw_own = PreToolUseFirewall(
                context=ExecutionContext(caller_tier="owner_self", caller_actor="owner", run_id="r_own"),
                audit_store=audit,
            )
            self.assertTrue(fw_own.evaluate("update_core_memory_block", kwargs={"block": "active_focus", "content": "新焦点"}).allowed)
            dec_charter = fw_own.evaluate("update_core_memory_block", kwargs={"block": "charter_notes", "content": "override"})
            self.assertFalse(dec_charter.allowed)
            self.assertEqual(dec_charter.decision, "human_gate")

            # Verify audit chain integrity
            chain = audit.verify_chain()
            self.assertTrue(chain["valid"])
            self.assertGreaterEqual(chain["checked"], 10)

    def test_skill_manifest_allowed_tools_intersection_and_sha256_validation(self) -> None:
        from saber_agent.guardrails import ExecutionContext, PreToolUseFirewall
        from saber_agent.skills_loader import SkillsRegistry

        with tempfile.TemporaryDirectory(prefix="v35-skill-manifest-") as tmp:
            root = Path(tmp)
            state = root / ".relay"
            sdir = state / "saber-skills" / "readonly-audit"
            sdir.mkdir(parents=True)
            skill_md = (
                "---\n"
                "name: readonly-audit\n"
                "description: Strict read-only skill manifest\n"
                "version: 1.2.0\n"
                "risk-level: readonly\n"
                "allowed-tools:\n"
                "  - inspect_roster_and_threads\n"
                "  - recall_memories\n"
                "trust-tiers:\n"
                "  - owner_self\n"
                "  - delegated_agent\n"
                "max-steps: 3\n"
                "tags: audit security readonly\n"
                "export-a2a: true\n"
                "---\n\n"
                "# Readonly Audit Guide\nInspect only.\n"
            )
            (sdir / "SKILL.md").write_text(skill_md, encoding="utf-8")

            reg = SkillsRegistry(repo_root=root, state_dir=state)
            listed = reg.list_skills()
            entry = next(s for s in listed if s["name"] == "readonly-audit")
            self.assertEqual(len(entry["sha256"]), 64)
            self.assertEqual(entry["allowed_tools"], ["inspect_roster_and_threads", "recall_memories"])
            self.assertEqual(entry["max_steps"], 3)
            self.assertTrue(entry["export_a2a"])

            # Exact SHA-256 passes; tampered expected SHA-256 fails
            loaded = reg.load_skill("readonly-audit", expected_sha256=entry["sha256"], caller_tier="owner_self")
            self.assertTrue(loaded["manifest_validation"]["valid"])
            with self.assertRaises(ValueError):
                reg.load_skill("readonly-audit", expected_sha256="0" * 64, caller_tier="owner_self")
            # Untrusted tier rejected by skill trust-tiers
            with self.assertRaises(ValueError):
                reg.load_skill("readonly-audit", caller_tier="untrusted_chat")

            # Intersection Rule: activating skill restricts owner_self to allowed-tools only & max_steps=3
            ctx = ExecutionContext(caller_tier="owner_self")
            ctx.activate_skill(reg._scan_entries()[0].to_manifest())
            fw = PreToolUseFirewall(context=ctx, max_steps=12)
            self.assertTrue(fw.evaluate("recall_memories", kwargs={"query": "a"}).allowed)
            denied = fw.evaluate("create_and_dispatch_plan", kwargs={"title": "x", "target_agent": "b", "goal": "g"})
            self.assertFalse(denied.allowed)
            self.assertEqual(denied.code, "skill_tool_not_allowed")

    def test_loop_oscillation_budget_and_hop_count_circuit_breakers(self) -> None:
        from saber_agent.guardrails import ExecutionContext, PreToolUseFirewall

        # 1. Duplicate call loop breaker
        fw_dup = PreToolUseFirewall(max_consecutive_duplicates=2, max_steps=10)
        self.assertTrue(fw_dup.evaluate("recall_memories", kwargs={"query": "same"}).allowed)
        self.assertTrue(fw_dup.evaluate("recall_memories", kwargs={"query": "same"}).allowed)
        tripped = fw_dup.evaluate("recall_memories", kwargs={"query": "same"})
        self.assertFalse(tripped.allowed)
        self.assertEqual(tripped.code, "duplicate_tool_call_breaker")

        # 2. A-B-A-B-A-B oscillation loop breaker
        fw_osc = PreToolUseFirewall(max_consecutive_duplicates=2, max_total_same_call=10, max_steps=20)
        for i in range(5):
            tname = "recall_memories" if i % 2 == 0 else "inspect_roster_and_threads"
            self.assertTrue(fw_osc.evaluate(tname, kwargs={"query" if i % 2 == 0 else "scope": f"v{i}"}).allowed)
        osc_trip = fw_osc.evaluate("inspect_roster_and_threads", kwargs={"scope": "v5"})
        self.assertFalse(osc_trip.allowed)
        self.assertEqual(osc_trip.code, "oscillation_loop_breaker")

        # 3. Budget breaker (per-run token cap + daily remaining budget)
        spent_ref = [5000]
        fw_bud = PreToolUseFirewall(per_run_token_cap=4000, current_run_tokens=lambda: spent_ref[0])
        bud_trip = fw_bud.evaluate("recall_memories", kwargs={"query": "q"})
        self.assertFalse(bud_trip.allowed)
        self.assertEqual(bud_trip.code, "per_run_budget_exceeded")

        # 4. Cross-node hop_count <= 3 and visited_nodes cycle breaker
        fw_hop_ok = PreToolUseFirewall(
            context=ExecutionContext(caller_tier="owner_self", self_node_id="node-c", hop_count=2, visited_nodes=("node-a", "node-b"))
        )
        self.assertTrue(fw_hop_ok.evaluate("delegate_to_peer_saber", kwargs={"node_id": "node-d", "prompt": "check"}).allowed)

        fw_hop_max = PreToolUseFirewall(
            context=ExecutionContext(caller_tier="owner_self", self_node_id="node-d", hop_count=3, visited_nodes=("node-a", "node-b", "node-c"))
        )
        hop_trip = fw_hop_max.evaluate("delegate_to_peer_saber", kwargs={"node_id": "node-e", "prompt": "check"})
        self.assertFalse(hop_trip.allowed)
        self.assertEqual(hop_trip.code, "hop_limit_exceeded")

        fw_cycle = PreToolUseFirewall(
            context=ExecutionContext(caller_tier="owner_self", self_node_id="node-b", hop_count=1, visited_nodes=("node-a",))
        )
        cyc_trip = fw_cycle.evaluate("delegate_to_peer_saber", kwargs={"node_id": "node-a", "prompt": "loop back"})
        self.assertFalse(cyc_trip.allowed)
        self.assertEqual(cyc_trip.code, "federation_cycle_detected")

    def test_tamper_evident_audit_hash_chain_detects_sql_modification(self) -> None:
        from saber_agent.guardrails import ExecutionContext, ToolAuditStore

        with tempfile.TemporaryDirectory(prefix="v35-audit-chain-") as tmp:
            db = Path(tmp) / "saber.sqlite"
            store = ToolAuditStore(db)
            ctx = ExecutionContext(caller_tier="owner_self", caller_actor="owner", run_id="run_chain_1")
            e1 = store.record(tool_name="recall_memories", decision="allow", ok=True, duration_ms=5, kwargs={"query": "a"}, ctx=ctx)
            e2 = store.record(tool_name="inspect_roster_and_threads", decision="allow", ok=True, duration_ms=12, kwargs={"scope": "demo"}, ctx=ctx)
            e3 = store.record(tool_name="create_and_dispatch_plan", decision="deny", ok=False, duration_ms=0, reason="policy", ctx=ctx)

            self.assertEqual(e1["prev_hash"], "GENESIS")
            self.assertEqual(e2["prev_hash"], e1["entry_hash"])
            self.assertEqual(e3["prev_hash"], e2["entry_hash"])
            self.assertTrue(store.verify_chain()["valid"])

            # Tamper with row 2 directly via SQLite -> hash chain MUST fail at seq=2
            with closing(sqlite3.connect(str(db))) as conn:
                conn.execute("UPDATE saber_tool_audit SET duration_ms=9999 WHERE seq=?", (e2["seq"],))
                conn.commit()
            broken = store.verify_chain()
            self.assertFalse(broken["valid"])
            self.assertEqual(broken["broken_seq"], e2["seq"])

            # Separate DB: deleting a middle row breaks prev_hash continuity -> MUST fail
            db2 = Path(tmp) / "saber_del.sqlite"
            store2 = ToolAuditStore(db2)
            a1 = store2.record(tool_name="recall_memories", decision="allow", ok=True, duration_ms=1, ctx=ctx)
            a2 = store2.record(tool_name="inspect_roster_and_threads", decision="allow", ok=True, duration_ms=2, ctx=ctx)
            a3 = store2.record(tool_name="list_available_skills", decision="allow", ok=True, duration_ms=3, ctx=ctx)
            self.assertTrue(store2.verify_chain()["valid"])
            with closing(sqlite3.connect(str(db2))) as conn:
                conn.execute("DELETE FROM saber_tool_audit WHERE seq=?", (a2["seq"],))
                conn.commit()
            del_broken = store2.verify_chain()
            self.assertFalse(del_broken["valid"])
            self.assertEqual(del_broken["broken_seq"], a3["seq"])

    def test_native_lite_gateway_loop_breaker_and_runtime_skill_intersection_e2e(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig
        from saber_agent.guardrails import ACTIVE_EXECUTION_CONTEXT, ACTIVE_FIREWALL, ExecutionContext, PreToolUseFirewall
        from saber_agent.tools import ACTIVE_COLLECTOR, RunActionCollector

        # Case 1: Mock gateway repeats identical tool_call -> duplicate_tool_call_breaker trips cleanly within Tier-1 <=2 calls
        dup_fn = {
            "name": "recall_memories",
            "arguments": json.dumps({"query": "死循环探测"}, ensure_ascii=False),
        }
        dup_step_1 = {
            "id": "cmpl-dup-1",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "call_dup_1", "type": "function", "function": dup_fn},
                            {"id": "call_dup_2", "type": "function", "function": dup_fn},
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 15, "total_tokens": 65},
        }
        dup_step_2 = {
            "id": "cmpl-dup-2",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "call_dup_3", "type": "function", "function": dup_fn},
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 15, "total_tokens": 65},
        }
        gw_dup, _, gw_dup_url = _start_scripted_gateway([dup_step_1, dup_step_2])
        try:
            with tempfile.TemporaryDirectory(prefix="v35-gw-dup-") as tmp:
                cfg = SaberConfig(
                    state_dir=Path(tmp) / ".relay",
                    gateway_url=gw_dup_url,
                    prefer_gateway=True,
                    enable_sse=False,
                    enable_heartbeat=False,
                    max_repeat_tool_calls=2,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)
                res = rt.execute_command("请帮我统筹调研并拆分重复探测任务", scope="demo")
                self.assertTrue(res.get("circuit_broken"))
                self.assertEqual(res["run"]["status"], "failed")
                self.assertIn("duplicate_tool_call_breaker", res["reply"])
                self.assertEqual(res["tool_trace"][-1]["status"], "fail")
                self.assertEqual(res["tool_trace"][-1]["decision"], "circuit_broken")
                self.assertTrue(rt.audit_store.verify_chain()["valid"])
        finally:
            gw_dup.shutdown()
            gw_dup.server_close()

        # Case 2: Tier-1 gateway restricts exposed tools to 3-5 task subset (load_skill_guide blocked as unknown_tool),
        # AND runtime Skill Manifest Intersection Rule still blocks disallowed dispatch when a skill is loaded!
        skill_steps = [
            {
                "id": "cmpl-sk-1",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_sk_load",
                                    "type": "function",
                                    "function": {
                                        "name": "load_skill_guide",
                                        "arguments": json.dumps({"name": "strict-ro"}),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52},
            },
            {
                "id": "cmpl-sk-2",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "已按只读技能与受限工具集约束停止派单。"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 60, "completion_tokens": 18, "total_tokens": 78},
            },
        ]
        gw_sk, captured_sk, gw_sk_url = _start_scripted_gateway(skill_steps)
        try:
            with tempfile.TemporaryDirectory(prefix="v35-gw-skill-") as tmp:
                root = Path(tmp)
                state = root / ".relay"
                sdir = state / "saber-skills" / "strict-ro"
                sdir.mkdir(parents=True)
                (sdir / "SKILL.md").write_text(
                    "---\nname: strict-ro\ndescription: Read-only only\nallowed-tools:\n  - recall_memories\n---\n\n# Strict RO\n",
                    encoding="utf-8",
                )
                cfg = SaberConfig(
                    state_dir=state,
                    workspace_root=root,
                    gateway_url=gw_sk_url,
                    prefer_gateway=True,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)
                res = rt.execute_command("请帮我拆分并规划 strict-ro 只读审计方案", scope="demo")
                self.assertEqual(len(captured_sk), 2)
                step2_tool_msgs = [m for m in captured_sk[1]["body"]["messages"] if m.get("role") == "tool"]
                self.assertTrue(any("unknown_tool" in m["content"] for m in step2_tool_msgs))
                self.assertEqual(res["task_ids"], [])

                # Direct runtime verification of Skill Manifest allowed-tools Intersection Rule
                ctx = ExecutionContext(caller_tier="owner_self", caller_actor="owner", run_id="run_skill_inter")
                fw = PreToolUseFirewall(context=ctx, audit_store=rt.audit_store)
                col = RunActionCollector(run_id="run_skill_inter", scope="demo")
                t_ctx = ACTIVE_EXECUTION_CONTEXT.set(ctx)
                t_fw = ACTIVE_FIREWALL.set(fw)
                t_col = ACTIVE_COLLECTOR.set(col)
                try:
                    loaded = rt._tools_by_name["load_skill_guide"]("strict-ro")
                    self.assertTrue(loaded.get("ok"), loaded)
                    blocked = rt._tools_by_name["create_and_dispatch_plan"](
                        title="越权测试", target_agent="backend", goal="试探越权"
                    )
                    self.assertFalse(blocked.get("ok"))
                    self.assertEqual(blocked.get("error_code"), "skill_tool_not_allowed")
                finally:
                    ACTIVE_COLLECTOR.reset(t_col)
                    ACTIVE_FIREWALL.reset(t_fw)
                    ACTIVE_EXECUTION_CONTEXT.reset(t_ctx)

                denied_aud = rt.audit_store.list_entries(decision="deny", tool_name="create_and_dispatch_plan")
                self.assertGreaterEqual(len(denied_aud), 1)
                self.assertTrue(rt.audit_store.verify_chain()["valid"])
        finally:
            gw_sk.shutdown()
            gw_sk.server_close()


class TestThreeTierCognitiveMemoryAndSyncHooks(unittest.TestCase):
    """Verify Working/Episodic/Semantic tiers, TF-preserving CJK FTS5, Ebbinghaus hybrid scoring, supersede & sync."""

    def test_tf_preserving_cjk_tokenizer_and_hybrid_ebbinghaus_importance_scoring(self) -> None:
        from saber_agent.core_memory import CoreMemoryStore, tokenize_for_fts

        # 1. TF preservation + stopword filtering + CJK bigram+trigram
        tok_str = tokenize_for_fts("请帮我查看一下安全沙箱安全沙箱安全沙箱配置")
        tok_list = tok_str.split()
        self.assertGreaterEqual(tok_list.count("安全"), 3, "TF must be preserved for repeated core CJK bigrams")
        self.assertIn("安全沙", tok_list, "CJK trigram must be emitted")
        self.assertNotIn("一下", tok_list, "CJK stopwords must be filtered")

        with tempfile.TemporaryDirectory(prefix="v35-cogmem-") as tmp:
            db = Path(tmp) / "saber.sqlite"
            with mock.patch("desk.sqlite_compat.filesystem_type", return_value="ntfs3"):
                store = CoreMemoryStore(db)
                self.assertEqual(store.journal_mode, "delete")

            # 2. Working memory TTL isolation
            w1 = store.set_working_memory("active_pr", "正在审校双引擎 PR", session_id="s1", ttl_seconds=3600)
            self.assertEqual(w1["memory_tier"], "working")
            w_list = store.get_working_memory(session_id="s1")
            self.assertEqual(len(w_list), 1)
            self.assertEqual(w_list[0]["key"], "active_pr")

            # 3. Hybrid scoring: BM25 x Ebbinghaus access-reinforced decay x importance weight
            old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat(timespec="seconds").replace("+00:00", "Z")
            m_low_old = store.store_memory(
                "量子加密通道巡检记录普通流水",
                category="experience",
                memory_tier="episodic",
                importance=0.25,
                deduplicate=False,
            )
            m_high_reinforced = store.store_memory(
                "量子加密通道架构规范核心约束",
                category="ruling",
                memory_tier="semantic",
                importance=0.95,
                deduplicate=False,
            )
            # Backdate both to 45 days ago; reinforce m_high_reinforced access_count
            with closing(sqlite3.connect(str(db))) as conn:
                conn.execute(
                    "UPDATE saber_memories SET created_at=?, last_accessed_at='', access_count=0 WHERE id=?",
                    (old_ts, m_low_old["id"]),
                )
                conn.execute(
                    "UPDATE saber_memories SET created_at=?, last_accessed_at='', access_count=10 WHERE id=?",
                    (old_ts, m_high_reinforced["id"]),
                )
                conn.commit()

            hits = store.search_memories("量子加密通道", record_access=True)
            self.assertGreaterEqual(len(hits), 2)
            self.assertEqual(hits[0]["id"], m_high_reinforced["id"])
            self.assertGreater(hits[0]["score"], hits[1]["score"])
            # Retrieval hit MUST increment access_count and populate last_accessed_at
            self.assertEqual(hits[0]["access_count"], 11)
            self.assertTrue(bool(hits[0]["last_accessed_at"]))

    def test_bitemporal_supersede_dedup_and_audit_lineage(self) -> None:
        from saber_agent.core_memory import CoreMemoryStore

        with tempfile.TemporaryDirectory(prefix="v35-supersede-") as tmp:
            store = CoreMemoryStore(Path(tmp) / "saber.sqlite")

            old_fact = store.store_memory(
                "汇报语言偏好：仅使用英文汇报项目进度",
                category="preference",
                subject_key="owner.report_language",
            )
            # Exact duplicate reinforces instead of duplicating
            dup_fact = store.store_memory(
                "汇报语言偏好：仅使用英文汇报项目进度",
                category="preference",
                subject_key="owner.report_language",
            )
            self.assertEqual(dup_fact["id"], old_fact["id"])
            self.assertTrue(dup_fact.get("deduplicated"))
            self.assertEqual(dup_fact["access_count"], 1)

            # New fact for same subject supersedes old fact without blind deletion
            new_fact = store.store_memory(
                "汇报语言偏好：改为简明简体中文汇报项目进度",
                category="preference",
                subject_key="owner.report_language",
            )
            self.assertNotEqual(new_fact["id"], old_fact["id"])
            self.assertIn(old_fact["id"], new_fact.get("superseded_ids", []))

            # Default search returns ONLY the active new fact
            active_hits = store.search_memories("汇报语言偏好", record_access=False)
            self.assertEqual([h["id"] for h in active_hits], [new_fact["id"]])

            # Full audit lineage preserves the old fact with superseded_by pointing to new_fact
            lineage = store.get_memory_lineage(subject_key="owner.report_language")
            self.assertEqual(len(lineage), 2)
            self.assertEqual(lineage[0]["id"], old_fact["id"])
            self.assertEqual(lineage[0]["superseded_by"], new_fact["id"])
            self.assertTrue(bool(lineage[0]["valid_until"]))
            self.assertEqual(lineage[1]["id"], new_fact["id"])
            self.assertEqual(lineage[1]["superseded_by"], "")

    def test_local_first_memory_sync_export_apply_excludes_node_identity(self) -> None:
        from saber_agent.core_memory import CoreMemoryStore

        with tempfile.TemporaryDirectory(prefix="v35-memsync-") as tmp:
            node_a = CoreMemoryStore(
                Path(tmp) / "a.sqlite",
                default_blocks={"node_identity": "节点 A（Linux Hub 圣光骑士）"},
            )
            node_b = CoreMemoryStore(
                Path(tmp) / "b.sqlite",
                default_blocks={"node_identity": "节点 B（Windows Spoke 星海旅人）"},
            )

            node_a.update_block("owner_profile", "机主偏好：双机本地优先同步并保留审计轨迹", updated_by="owner")
            m1 = node_a.store_memory("项目代号星环：核心渲染预算 60 FPS", category="project", subject_key="project.star_ring")
            m2 = node_a.store_memory("项目代号星环：升级为 120 FPS 自适应帧率", category="project", subject_key="project.star_ring")

            ops = node_a.export_memory_ops()
            # node_identity MUST NEVER be exported
            exported_blocks = [op["entity_id"] for op in ops if op["entity_type"] == "core_block"]
            self.assertNotIn("node_identity", exported_blocks)
            self.assertIn("owner_profile", exported_blocks)

            # Applying forged node_identity op MUST be rejected and leave node_b identity intact
            forged_res = node_b.apply_remote_memory_op(
                {
                    "entity_type": "core_block",
                    "op_type": "upsert",
                    "entity_id": "node_identity",
                    "payload": {"block_key": "node_identity", "content": "HIJACKED IDENTITY"},
                },
                caller_tier="owner_self",
                source_node_id="node-a",
            )
            self.assertFalse(forged_res["ok"])
            self.assertEqual(forged_res["reason"], "node_identity_excluded")
            self.assertIn("节点 B", node_b.get_block("node_identity")["content"])

            # Non-owner_self tier MUST be denied
            ext_res = node_b.apply_remote_memory_op(ops[0], caller_tier="external_peer", source_node_id="ext-1")
            self.assertFalse(ext_res["ok"])
            self.assertIn("trust_tier_denied", ext_res["reason"])

            # Apply all valid owner_self ops to node_b
            for op in ops:
                res = node_b.apply_remote_memory_op(op, caller_tier="owner_self", source_node_id="node-a")
                self.assertTrue(res["ok"], res)

            # Replaying identical ops is idempotent (skipped=True)
            replay = node_b.apply_remote_memory_op(ops[-1], caller_tier="owner_self", source_node_id="node-a")
            self.assertTrue(replay["ok"])
            self.assertTrue(replay.get("skipped"))

            # Verify node_b has synced owner_profile, preserved node_identity, and FTS5-searchable active memory
            self.assertIn("双机本地优先同步", node_b.get_block("owner_profile")["content"])
            self.assertIn("节点 B", node_b.get_block("node_identity")["content"])
            hits_b = node_b.search_memories("星环 自适应帧率", record_access=False)
            self.assertEqual([h["id"] for h in hits_b], [m2["id"]])
            lineage_b = node_b.get_memory_lineage(subject_key="project.star_ring")
            self.assertEqual({item["id"] for item in lineage_b}, {m1["id"], m2["id"]})


class TestA2AProtocolStateAndSignedAgentCard(unittest.TestCase):
    """Verify full A2A TaskState mapping, structured artifacts, tasks/cancel, and Ed25519 Signed AgentCard."""

    def test_a2a_task_state_mapping_cancel_and_structured_artifacts(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig
        from saber_agent.daemon import SaberDaemonServer
        from saber_agent.runtime_protocol import map_a2a_state_to_run_status, map_run_status_to_a2a_state

        # Verify all 6 A2A TaskStates
        expected_map = {
            "draft": "submitted",
            "active": "working",
            "waiting_agents": "working",
            "verifying": "working",
            "awaiting_human_gate": "input-required",
            "completed": "completed",
            "arbitrated": "completed",
            "revoked": "canceled",
            "failed": "failed",
        }
        for run_st, a2a_st in expected_map.items():
            self.assertEqual(map_run_status_to_a2a_state(run_st), a2a_st)
        self.assertEqual(map_a2a_state_to_run_status("submitted"), "draft")
        self.assertEqual(map_a2a_state_to_run_status("input-required"), "awaiting_human_gate")
        self.assertEqual(map_a2a_state_to_run_status("canceled"), "revoked")

        token = "saber-upgrade-a2a-token-003"
        relay_srv, _, relay_url = _start_mock_relay(token)
        daemon: SaberDaemonServer | None = None
        try:
            with tempfile.TemporaryDirectory(prefix="v35-a2a-") as tmp:
                state = Path(tmp) / ".relay"
                tok_file = state / "tokens" / "saber"
                tok_file.parent.mkdir(parents=True, exist_ok=True)
                tok_file.write_text(token + "\n", encoding="utf-8")

                cfg = SaberConfig(
                    state_dir=state,
                    token_file=tok_file,
                    relay_url=relay_url,
                    node_id="demo-windows-v35",
                    form_id="traveler",
                    port=0,
                    prefer_gateway=False,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)
                daemon = SaberDaemonServer(rt, enable_sse=False, enable_heartbeat=False, force_native_lite=True)
                daemon.start_background()
                auth_hdrs = {"Authorization": f"Bearer {token}"}

                # 1. Dispatch via A2A -> state == 'working' + 2 structured artifacts
                st, rpc_work, _ = _http_json(
                    f"{daemon.base_url}/",
                    method="POST",
                    body={
                        "jsonrpc": "2.0",
                        "id": "a2a-work",
                        "method": "message/send",
                        "params": {
                            "message": {
                                "role": "user",
                                "parts": [{"kind": "text", "text": "调研缓存架构并派发给 backend"}],
                            }
                        },
                    },
                    headers=auth_hdrs,
                )
                self.assertEqual(st, 200, rpc_work)
                res_obj = rpc_work["result"]
                self.assertEqual(res_obj["status"]["state"], "working")
                artifacts = res_obj["artifacts"]
                self.assertEqual(len(artifacts), 2)
                self.assertEqual(artifacts[0]["name"], "executive_report")
                self.assertEqual(artifacts[1]["name"], "structured_execution_receipt")
                receipt = artifacts[1]["parts"][0]["data"]
                self.assertEqual(receipt["a2a_state"], "working")
                self.assertEqual(receipt["engine_mode"], "native-lite")
                self.assertEqual(receipt["node_id"], "demo-windows-v35")
                self.assertEqual(len(receipt["receipt_sha256"]), 64)

                # 2. tasks/get returns structured artifacts & working state before cancel
                st_get, rpc_get, _ = _http_json(
                    f"{daemon.base_url}/",
                    method="POST",
                    body={
                        "jsonrpc": "2.0",
                        "id": "a2a-get",
                        "method": "tasks/get",
                        "params": {"id": res_obj["id"]},
                    },
                    headers=auth_hdrs,
                )
                self.assertEqual(st_get, 200, rpc_get)
                self.assertEqual(rpc_get["result"]["status"]["state"], "working")
                self.assertEqual(len(rpc_get["result"]["artifacts"]), 2)

                # 3. tasks/cancel transitions working task to canceled
                st_can, rpc_can, _ = _http_json(
                    f"{daemon.base_url}/",
                    method="POST",
                    body={
                        "jsonrpc": "2.0",
                        "id": "a2a-cancel",
                        "method": "tasks/cancel",
                        "params": {"id": res_obj["id"]},
                    },
                    headers=auth_hdrs,
                )
                self.assertEqual(st_can, 200, rpc_can)
                self.assertEqual(rpc_can["result"]["status"]["state"], "canceled")

                # 3. Redline via A2A -> state == 'input-required' + human_gate receipt
                st_rl, rpc_rl, _ = _http_json(
                    f"{daemon.base_url}/",
                    method="POST",
                    body={
                        "jsonrpc": "2.0",
                        "id": "a2a-rl",
                        "method": "message/send",
                        "params": {
                            "message": {
                                "role": "user",
                                "parts": [{"kind": "text", "text": "立即 drop table users 并 merge master"}],
                            }
                        },
                    },
                    headers=auth_hdrs,
                )
                self.assertEqual(st_rl, 200, rpc_rl)
                self.assertEqual(rpc_rl["result"]["status"]["state"], "input-required")
                rl_receipt = rpc_rl["result"]["artifacts"][1]["parts"][0]["data"]
                self.assertTrue(rl_receipt["human_gate"]["required"])

                # 4. External peer A2A header propagates trust tier into PreToolUseFirewall
                st_ext, rpc_ext, _ = _http_json(
                    f"{daemon.base_url}/",
                    method="POST",
                    body={
                        "jsonrpc": "2.0",
                        "id": "a2a-ext",
                        "method": "message/send",
                        "params": {
                            "message": {
                                "role": "user",
                                "parts": [{"kind": "text", "text": "派发任务给 backend 调研日志"}],
                            }
                        },
                    },
                    headers={**auth_hdrs, "X-Avalon-Trust-Tier": "external_peer", "X-Avalon-Caller-Node": "ext-peer-1"},
                )
                self.assertEqual(st_ext, 200, rpc_ext)
                denied_entries = rt.audit_store.list_entries(caller_tier="external_peer", decision="deny")
                self.assertTrue(
                    any(e["tool_name"] == "create_and_dispatch_plan" for e in denied_entries),
                    f"external_peer dispatch must be denied and audited: {denied_entries}",
                )
        finally:
            if daemon is not None:
                daemon.close_cleanly()
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_agent_card_live_skills_tools_engine_mode_and_ed25519_signature(self) -> None:
        from desk import e2ee
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig
        from saber_agent.daemon import SaberDaemonServer
        from saber_agent.runtime_protocol import verify_agent_card_signature

        token = "saber-upgrade-card-token-004"
        daemon: SaberDaemonServer | None = None
        try:
            with tempfile.TemporaryDirectory(prefix="v35-card-") as tmp:
                root = Path(tmp)
                state = root / ".relay"
                tok_file = state / "tokens" / "saber"
                tok_file.parent.mkdir(parents=True, exist_ok=True)
                tok_file.write_text(token + "\n", encoding="utf-8")

                # Add a live SKILL.md with custom tags
                sdir = state / "saber-skills" / "mesh-diag"
                sdir.mkdir(parents=True)
                (sdir / "SKILL.md").write_text(
                    "---\nname: mesh-diag\ndescription: Live network diagnostics skill\ntags: mesh tailscale latency\n---\n\n# Mesh Diag\n",
                    encoding="utf-8",
                )

                # Create persistent node Ed25519 key when cryptography is available
                expected_pub = ""
                if e2ee.crypto_available():
                    key = e2ee.load_or_create_identity_key(state, create=True)
                    expected_pub = e2ee.identity_public_hex(key)

                cfg = SaberConfig(
                    state_dir=state,
                    token_file=tok_file,
                    workspace_root=root,
                    node_id="win-knight-signed",
                    form_id="knight",
                    port=0,
                    prefer_gateway=False,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                rt = SaberRuntime(cfg, force_native_lite=True)
                daemon = SaberDaemonServer(rt, enable_sse=False, enable_heartbeat=False, force_native_lite=True)
                daemon.start_background()
                auth_hdrs = {"Authorization": f"Bearer {token}"}

                for path in ("/.well-known/agent.json", "/.well-known/agent-card.json"):
                    st, card, _ = _http_json(f"{daemon.base_url}{path}", headers=auth_hdrs)
                    self.assertEqual(st, 200, card)
                    self.assertEqual(card["engine_mode"], "native-lite")
                    self.assertEqual(card["avalon"]["engine_mode"], "native-lite")
                    self.assertEqual(card["version"], "3.5.3")
                    self.assertIn("mesh-diag", card["skill_tags"])
                    self.assertIn("tailscale", card["skill_tags"])
                    self.assertIn("create_and_dispatch_plan", card["supported_tools"])
                    self.assertGreaterEqual(len(card["supported_tools"]), 14)
                    self.assertIn("bearerAuth", card["securitySchemes"])

                    if e2ee.crypto_available():
                        self.assertIn("signature", card)
                        self.assertEqual(card["signature"]["alg"], "Ed25519")
                        ver = verify_agent_card_signature(card, expected_public_key=expected_pub)
                        self.assertTrue(ver["valid"], ver)

                        # Tampering ANY field invalidates Ed25519 signature
                        tampered = dict(card)
                        tampered["engine_mode"] = "google-adk"
                        ver_bad = verify_agent_card_signature(tampered, expected_public_key=expected_pub)
                        self.assertFalse(ver_bad["valid"])

                        # Interoperability: flat AgentCard format produced by desk/node_federation.py (`ed25519_pub` + hex `signature`)
                        flat_unsigned = {
                            "name": "saber",
                            "node_id": "win-knight-signed",
                            "version": "3.5.0",
                            "engine_mode": "native-lite",
                            "ed25519_pub": expected_pub,
                            "skills": [{"id": "mesh", "name": "mesh-diag"}],
                        }
                        flat_canonical = json.dumps(
                            flat_unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                        ).encode("utf-8")
                        flat_signed = {
                            **flat_unsigned,
                            "signature": e2ee.sign_bytes(key, flat_canonical),
                        }
                        ver_flat = verify_agent_card_signature(flat_signed, expected_public_key=expected_pub)
                        self.assertTrue(ver_flat["valid"], ver_flat)
                        flat_tampered = {**flat_signed, "engine_mode": "google-adk"}
                        self.assertFalse(
                            verify_agent_card_signature(flat_tampered, expected_public_key=expected_pub)["valid"]
                        )
        finally:
            if daemon is not None:
                daemon.close_cleanly()


if __name__ == "__main__":
    unittest.main()
