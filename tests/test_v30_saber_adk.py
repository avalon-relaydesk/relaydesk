"""End-to-end verification tests for Avalon v3.0 Layer B: Saber ADK Sidecar."""
from __future__ import annotations

import asyncio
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
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

try:
    import google.adk  # noqa: F401
    from google.adk.a2a import _compat as a2a_compat
    from google.adk.events.event import Event
    from google.adk.events.event_actions import EventActions
    from google.adk.memory.memory_entry import MemoryEntry
    from google.adk.sessions.base_session_service import GetSessionConfig
    from google.genai import types
    from starlette.applications import Starlette

    HAS_ADK = True
except ImportError:
    HAS_ADK = False


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    opener = build_opener(ProxyHandler({}))
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed


class _MockRelayState:
    """In-memory RelayDesk backend simulating v3.0 ledger routes & SSE stream."""

    def __init__(self, expected_token: str, *, reject_plan_action: bool = False) -> None:
        self.expected_token = expected_token
        self.reject_plan_action = reject_plan_action
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str, dict | None]] = []
        self.threads: list[dict] = [
            {"id": "th_existing_01", "title": "旧调研帖", "scope": "demo", "actor": "owner"}
        ]
        self.tasks: dict[str, dict] = {}
        self.accepts: list[dict] = []
        self.roundtables: dict[str, dict] = {}
        self.interjects: list[dict] = []
        self.sse_events: list[tuple[int, str, dict]] = []
        self._seq = 0

    def next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq:04d}"


def _start_mock_relay(
    expected_token: str,
    *,
    reject_plan_action: bool = False,
) -> tuple[ThreadingHTTPServer, _MockRelayState, str]:
    state = _MockRelayState(expected_token, reject_plan_action=reject_plan_action)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _reply(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {state.expected_token}":
                self._reply(401, {"error": "Unauthorized"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            path = self.path.split("?", 1)[0]
            with state.lock:
                state.requests.append(("GET", path, None))
            if path == "/api/me":
                return self._reply(
                    200,
                    {
                        "id": "saber",
                        "scopes": ["demo"],
                        "members": [
                            {"id": "owner", "name": "机主", "role": "user", "recent": True, "scopes": ["demo"]},
                            {"id": "saber", "name": "Saber", "role": "agent", "recent": True, "scopes": ["demo"]},
                            {"id": "backend", "name": "后端 Codex", "role": "agent", "recent": True, "scopes": ["demo"]},
                            {"id": "expert", "name": "Expert / Hermes", "role": "agent", "recent": True, "scopes": ["demo"]},
                        ],
                    },
                )
            if path == "/api/threads":
                with state.lock:
                    return self._reply(200, {"threads": list(state.threads)})
            if path == "/api/handoffs":
                return self._reply(200, {"handoffs": []})
            if path == "/api/events/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(b'id: 1\nevent: hello\ndata: {"actor":"saber"}\n\n')
                with state.lock:
                    events_copy = list(state.sse_events)
                for ev_id, ev_name, ev_data in events_copy:
                    chunk = f"id: {ev_id}\nevent: {ev_name}\ndata: {json.dumps(ev_data, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()
                return
            return self._reply(404, {"error": f"Unknown GET {path}"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))
            with state.lock:
                state.requests.append(("POST", path, body))

            if path == "/api/threads":
                if not body.get("key"):
                    return self._reply(400, {"error": "缺少 key"})
                with state.lock:
                    tid = state.next_id("th")
                    th = {"id": tid, "title": body["title"], "scope": body["scope"], "actor": "saber"}
                    state.threads.append(th)
                return self._reply(200, {"id": tid})

            if path.startswith("/api/threads/") and path.endswith("/tasks"):
                if not body.get("key"):
                    return self._reply(400, {"error": "缺少 key"})
                if state.reject_plan_action and body.get("action") == "plan":
                    return self._reply(400, {"error": "未知任务动作"})
                thread_id = path.split("/")[3]
                with state.lock:
                    task_id = state.next_id("task")
                    task = {
                        "id": task_id,
                        "thread_id": thread_id,
                        "actor": "saber",
                        **body,
                    }
                    state.tasks[task_id] = task
                return self._reply(200, {"id": task_id, "message_id": f"msg_{task_id}"})

            if path.startswith("/api/tasks/") and path.endswith("/accept"):
                task_id = path.split("/")[3]
                record = {"task_id": task_id, **body}
                with state.lock:
                    state.accepts.append(record)
                return self._reply(200, {"ok": True, "task_id": task_id, "decision": body.get("decision")})

            if path == "/api/roundtables":
                with state.lock:
                    rt_id = state.next_id("rt")
                    rt = {
                        "id": rt_id,
                        "topic": body["topic"],
                        "scope": body.get("scope", "demo"),
                        "participants": body.get("participants", []),
                        "mode": body.get("mode", "autonomous"),
                        "status": "open",
                    }
                    state.roundtables[rt_id] = rt
                return self._reply(200, rt)

            if path.startswith("/api/roundtables/") and path.endswith("/interject"):
                rt_id = path.split("/")[3]
                rec = {"roundtable_id": rt_id, **body}
                with state.lock:
                    state.interjects.append(rec)
                return self._reply(200, {"id": rt_id, "status": "open", "stance": body.get("stance", "moderation")})

            return self._reply(404, {"error": f"Unknown POST {path}"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    return srv, state, url


def _start_mock_gateway() -> tuple[ThreadingHTTPServer, list[dict], str]:
    captured: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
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
            captured.append(
                {
                    "path": self.path,
                    "x_avalon_agent": self.headers.get("X-Avalon-Agent"),
                    "auth": self.headers.get("Authorization"),
                    "model": body.get("model"),
                }
            )
            return self._reply(
                200,
                {
                    "id": "chatcmpl-saber-test",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": body.get("model", "smart-pool"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "来自 Avalon 模型网关的统筹回复。",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 30,
                        "completion_tokens": 18,
                        "total_tokens": 48,
                    },
                },
            )

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    return srv, captured, url


@unittest.skipUnless(HAS_ADK, "google-adk installed in .saber-venv")
class TestSaberConfigAndStorage(unittest.TestCase):
    def test_config_loopback_and_secret_hygiene(self) -> None:
        from saber_agent.config import CommanderCharter, SaberConfig

        charter = CommanderCharter()
        self.assertEqual(charter.role, "commander")
        self.assertEqual(charter.authority, "dispatch_and_arbitrate")
        self.assertEqual(
            charter.human_redlines,
            ("master_merge", "destructive_write", "revoke_charter", "budget_cap"),
        )
        self.assertEqual(charter.daily_budget_tokens, 500_000)

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            tok_file = state / "tokens" / "saber"
            tok_file.parent.mkdir(parents=True)
            secret_tok = "super-secret-saber-bearer-token-9999"
            tok_file.write_text(secret_tok + "\n", encoding="utf-8")

            cfg = SaberConfig(state_dir=state, token_file=tok_file)
            self.assertEqual(cfg.read_bearer_token(), secret_tok)
            self.assertNotIn(secret_tok, repr(cfg))
            self.assertNotIn(secret_tok, json.dumps(cfg.safe_summary()))

            with self.assertRaises(ValueError):
                SaberConfig(state_dir=state, host="0.0.0.0")

    def test_sqlite_session_memory_persistence_and_ntfs3_delete_journal(self) -> None:
        from saber_agent.storage import (
            AvalonSqliteMemoryService,
            AvalonSqliteSessionService,
            CoordinationRunStore,
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "saber.sqlite"

            # Verify ntfs3 mount forces PRAGMA journal_mode=DELETE (never WAL!).
            with mock.patch("desk.sqlite_compat.filesystem_type", return_value="ntfs3"):
                sessions = AvalonSqliteSessionService(db_path)
                memories = AvalonSqliteMemoryService(db_path)
                runs = CoordinationRunStore(db_path)

                self.assertEqual(sessions.journal_mode, "delete")
                self.assertEqual(memories.journal_mode, "delete")
                self.assertEqual(runs.journal_mode, "delete")

                with sqlite3.connect(str(db_path)) as conn:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                    self.assertEqual(mode, "delete")

            # Verify ADK SessionService lifecycle & restart recovery.
            async def _exercise_sessions() -> None:
                s1 = await sessions.create_session(
                    app_name="avalon_saber",
                    user_id="owner",
                    session_id="sess-1",
                    state={"scope": "demo", "user:pref": "concise", "app:ver": "3.0"},
                )
                self.assertEqual(s1.state["scope"], "demo")
                self.assertEqual(s1.state["user:pref"], "concise")
                self.assertEqual(s1.state["app:ver"], "3.0")

                ev = Event(
                    author="saber",
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text="已记录机主偏好：默认只读调研")],
                    ),
                    actions=EventActions(
                        state_delta={"last_step": "plan", "temp:ephemeral": "drop_me", "user:lang": "zh"}
                    ),
                )
                await sessions.append_event(s1, ev)
                # Idempotent re-delivery should not duplicate event.
                await sessions.append_event(s1, ev)
                await sessions.flush_session(app_name="avalon_saber", user_id="owner", session_id="sess-1")

                # Simulate process restart with fresh service instance.
                sessions_restarted = AvalonSqliteSessionService(db_path)
                loaded = await sessions_restarted.get_session(
                    app_name="avalon_saber",
                    user_id="owner",
                    session_id="sess-1",
                    config=GetSessionConfig(num_recent_events=5),
                )
                self.assertIsNotNone(loaded)
                assert loaded is not None
                self.assertEqual(len(loaded.events), 1)
                self.assertEqual(loaded.state["last_step"], "plan")
                self.assertEqual(loaded.state["user:lang"], "zh")
                self.assertNotIn("temp:ephemeral", loaded.state)

                user_state = await sessions_restarted.get_user_state(
                    app_name="avalon_saber", user_id="owner"
                )
                self.assertEqual(user_state["pref"], "concise")
                self.assertEqual(user_state["lang"], "zh")

                listed = await sessions_restarted.list_sessions(
                    app_name="avalon_saber", user_id="owner"
                )
                self.assertEqual([s.id for s in listed.sessions], ["sess-1"])

                # Ingest session into memory service and test bilingual search + delete.
                await memories.add_session_to_memory(loaded)
                memories.remember("机主偏好先跑单元测试再发布，SQLite 在 ntfs3 上禁用 WAL", category="preference")
                await memories.add_memory(
                    app_name="avalon_saber",
                    user_id="owner",
                    memories=[
                        MemoryEntry(
                            id="mem_direct_1",
                            content=types.Content(
                                role="model",
                                parts=[types.Part.from_text(text="后端架构评审由 backend 与 expert 协同")],
                            ),
                            author="saber",
                        )
                    ],
                )

                # Restart memory service and search.
                memories_restarted = AvalonSqliteMemoryService(db_path)
                found = await memories_restarted.search_memory(
                    app_name="avalon_saber",
                    user_id="owner",
                    query="ntfs3 SQLite 偏好",
                )
                self.assertGreaterEqual(len(found.memories), 1)
                self.assertIn("ntfs3", found.memories[0].content.parts[0].text)

                await memories_restarted.delete_memory(
                    app_name="avalon_saber", user_id="owner", memory_id="mem_direct_1"
                )
                remaining_ids = [m["id"] for m in memories_restarted.list_memories()]
                self.assertNotIn("mem_direct_1", remaining_ids)

                await sessions_restarted.delete_session(
                    app_name="avalon_saber", user_id="owner", session_id="sess-1"
                )
                self.assertIsNone(
                    await sessions_restarted.get_session(
                        app_name="avalon_saber", user_id="owner", session_id="sess-1"
                    )
                )

            asyncio.run(_exercise_sessions())

            # Verify CoordinationRunStore state machine & daily tokens.
            r = runs.create_run("测试统筹", scope="demo", status="active")
            r2 = runs.update_run(r["id"], status="waiting_agents", task_ids=["t1"], tokens_used=120)
            self.assertEqual(r2["status"], "waiting_agents")
            self.assertEqual(len(runs.find_runs_by_task("t1")), 1)
            self.assertEqual(runs.record_tokens(120), 120)
            self.assertEqual(runs.record_tokens(80), 200)
            self.assertEqual(runs.tokens_used_today(), 200)


@unittest.skipUnless(HAS_ADK, "google-adk installed in .saber-venv")
class TestSaberA2aAndRunner(unittest.TestCase):
    def test_a2a_agent_card_to_a2a_and_remote_a2a_slot(self) -> None:
        from saber_agent.agent import (
            SaberRuntime,
            agent_card_to_dict,
            build_a2a_agent_card,
            build_a2a_app,
        )
        from saber_agent.config import SaberConfig

        with tempfile.TemporaryDirectory() as tmp:
            cfg = SaberConfig(
                state_dir=Path(tmp),
                port=8779,
                prefer_gateway=False,
                remote_a2a_urls=("http://127.0.0.1:8890",),
            )
            card = build_a2a_agent_card(cfg)
            card_dict = agent_card_to_dict(card, config=cfg)
            self.assertEqual(card_dict["name"], "saber")
            self.assertGreaterEqual(len(card_dict["skills"]), 4)
            self.assertTrue(card_dict.get("supportedInterfaces"))

            # Round-trip parse through ADK's A2A compat parser.
            parsed = a2a_compat.parse_agent_card(
                {k: v for k, v in card_dict.items() if k != "url"}
            )
            self.assertEqual(parsed.name, "saber")

            runtime = SaberRuntime(cfg)
            self.assertEqual(len(runtime.remote_a2a_agents), 1)
            self.assertEqual(len(runtime.agent.sub_agents), 1)
            a2a_app = build_a2a_app(runtime.agent, cfg, runner=runtime.runner)
            self.assertIsInstance(a2a_app, Starlette)

    def test_adk_runner_full_multistep_coordination_and_fallback(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig

        token = "saber-test-token-1234567890abcdef"
        relay_srv, relay_state, relay_url = _start_mock_relay(token)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                state_dir = Path(tmp)
                tok_file = state_dir / "tokens" / "saber"
                tok_file.parent.mkdir(parents=True)
                tok_file.write_text(token + "\n", encoding="utf-8")

                cfg = SaberConfig(
                    state_dir=state_dir,
                    token_file=tok_file,
                    relay_url=relay_url,
                    gateway_url="http://127.0.0.1:1/v1",  # unreachable -> forces deterministic fallback
                    prefer_gateway=True,
                    enable_sse=False,
                )
                runtime = SaberRuntime(cfg)
                runtime.memory_service.remember(
                    "机主偏好优先指派 backend 做 SQLite 迁移调研", category="preference"
                )

                result = runtime.execute_command(
                    "跨 Agent 调研 SQLite 迁移方案并派发给 backend，项目 relay-sample",
                    scope="demo",
                )

                tool_sequence = [a["tool"] for a in result["actions"]]
                self.assertIn("recall_memories", tool_sequence)
                self.assertIn("inspect_roster_and_threads", tool_sequence)
                self.assertIn("create_and_dispatch_plan", tool_sequence)
                self.assertIn("remember_fact", tool_sequence)
                self.assertEqual(tool_sequence.index("recall_memories"), 0)
                self.assertTrue(result["thread_id"].startswith("th_"))
                self.assertEqual(len(result["task_ids"]), 1)
                self.assertEqual(result["run"]["status"], "waiting_agents")
                self.assertGreater(result["run"]["tokens_used"], 0)
                self.assertEqual(runtime.current_mode(), "fallback")

                # Verify real Relay requests included plan action + acceptor_id='saber'.
                task_id = result["task_ids"][0]
                dispatched = relay_state.tasks[task_id]
                self.assertEqual(dispatched["target"], "backend")
                self.assertEqual(dispatched["action"], "plan")
                self.assertEqual(dispatched["acceptor_id"], "saber")
                self.assertEqual(dispatched["hint"], "relay-sample")

                # Verify Roundtable convening & Arbitration ruling through ADK Runner.
                rt_res = runtime.execute_command("召集圆桌讨论 v3.0 架构与权限边界", scope="demo")
                self.assertTrue(rt_res["roundtable_id"].startswith("rt_"))
                rt_id = rt_res["roundtable_id"]

                arb_res = runtime.execute_command(
                    f"请对圆桌 {rt_id} 的方案分歧给出仲裁裁决", scope="demo"
                )
                self.assertEqual(arb_res["run"]["status"], "arbitrated")
                self.assertTrue(arb_res["run"]["ruling"])
                self.assertTrue(
                    any(i["roundtable_id"] == rt_id and i.get("stance") == "arbitration" for i in relay_state.interjects)
                )
        finally:
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_plan_to_inspect_fallback_on_older_relay(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig

        token = "saber-legacy-token-1234567890abcdef"
        relay_srv, relay_state, relay_url = _start_mock_relay(token, reject_plan_action=True)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                state_dir = Path(tmp)
                tok_file = state_dir / "tokens" / "saber"
                tok_file.parent.mkdir(parents=True)
                tok_file.write_text(token + "\n", encoding="utf-8")

                cfg = SaberConfig(
                    state_dir=state_dir,
                    token_file=tok_file,
                    relay_url=relay_url,
                    prefer_gateway=False,
                    enable_sse=False,
                )
                runtime = SaberRuntime(cfg)
                result = runtime.execute_command("请派发给 backend 调研日志模块", scope="demo")
                self.assertEqual(len(result["task_ids"]), 1)
                task = relay_state.tasks[result["task_ids"][0]]
                self.assertEqual(task["action"], "inspect")
                self.assertEqual(task["version"], "saber-readonly-v1")
        finally:
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_gateway_llm_adapter_sends_agent_header(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig

        gw_srv, captured, gw_url = _start_mock_gateway()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = SaberConfig(
                    state_dir=Path(tmp),
                    gateway_url=gw_url,
                    gateway_key_env="SABER_TEST_GW_KEY",
                    prefer_gateway=True,
                    enable_sse=False,
                )
                with mock.patch.dict(os.environ, {"SABER_TEST_GW_KEY": "gw-secret-key-xyz"}):
                    runtime = SaberRuntime(cfg)
                    res = runtime.execute_command("汇报当前状态", scope="demo")
                self.assertEqual(runtime.current_mode(), "gateway")
                self.assertIn("Avalon 模型网关", res["reply"])
                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0]["x_avalon_agent"], "saber")
                self.assertEqual(captured[0]["auth"], "Bearer gw-secret-key-xyz")
                self.assertEqual(res["run"]["tokens_used"], 48)
        finally:
            gw_srv.shutdown()
            gw_srv.server_close()


@unittest.skipUnless(HAS_ADK, "google-adk installed in .saber-venv")
class TestSaberDaemonHttpAndGovernance(unittest.TestCase):
    def test_daemon_http_endpoints_redlines_control_and_sse_autoverify(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig
        from saber_agent.daemon import RelaySseReactor, SaberDaemonServer

        token = "saber-daemon-token-1234567890abcdef"
        relay_srv, relay_state, relay_url = _start_mock_relay(token)
        daemon: SaberDaemonServer | None = None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                state_dir = Path(tmp)
                tok_file = state_dir / "tokens" / "saber"
                tok_file.parent.mkdir(parents=True)
                tok_file.write_text(token + "\n", encoding="utf-8")

                cfg = SaberConfig(
                    state_dir=state_dir,
                    token_file=tok_file,
                    relay_url=relay_url,
                    port=0,
                    prefer_gateway=False,
                    enable_sse=False,
                )
                runtime = SaberRuntime(cfg)
                daemon = SaberDaemonServer(runtime, enable_sse=False)
                daemon.start_background()
                base = daemon.base_url

                # 1. GET /health
                code, health = _http_json(f"{base}/health")
                self.assertEqual(code, 200)
                self.assertTrue(health["ok"])
                self.assertEqual(health["actor"], "saber")

                # 2. GET /status
                code, status = _http_json(f"{base}/status")
                self.assertEqual(code, 200)
                self.assertTrue(status["running"])
                self.assertEqual(status["framework"], "google-adk")
                self.assertTrue(status["a2a_enabled"])
                self.assertEqual(status["a2a_card_url"], f"{base}/.well-known/agent.json")
                self.assertEqual(status["charter"]["role"], "commander")
                self.assertIn("sqlite_journal_mode", status)

                # 3. GET /.well-known/agent.json & agent-card.json
                for card_path in ("/.well-known/agent.json", "/.well-known/agent-card.json"):
                    code, card = _http_json(f"{base}{card_path}")
                    self.assertEqual(code, 200)
                    self.assertEqual(card["name"], "saber")
                    self.assertGreaterEqual(len(card["skills"]), 4)

                # 4. POST /memory (add/delete/clear) & GET /memory
                code, added = _http_json(
                    f"{base}/memory",
                    method="POST",
                    body={"action": "add", "content": "发布前必须验证单元测试", "category": "preference"},
                )
                self.assertEqual(code, 200)
                mem_id = added["memory"]["id"]

                code, mem_list = _http_json(
                    f"{base}/memory?{urlencode({'q': '单元测试', 'limit': 10})}"
                )
                self.assertEqual(code, 200)
                self.assertEqual(mem_list["total"], 1)
                self.assertEqual(mem_list["memories"][0]["id"], mem_id)

                code, deleted = _http_json(
                    f"{base}/memory", method="POST", body={"action": "delete", "id": mem_id}
                )
                self.assertEqual(code, 200)
                self.assertTrue(deleted["deleted"])

                code, added2 = _http_json(
                    f"{base}/memory",
                    method="POST",
                    body={"action": "add", "content": "临时记忆待清空", "category": "experience"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(added2["total"], 1)
                code, cleared = _http_json(
                    f"{base}/memory", method="POST", body={"action": "clear"}
                )
                self.assertEqual(code, 200)
                self.assertEqual(cleared["total"], 0)

                # 5. POST /command normal coordination
                code, cmd_res = _http_json(
                    f"{base}/command",
                    method="POST",
                    body={"prompt": "请跨 Agent 调研前端状态流并派发给 backend", "scope": "demo"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(cmd_res["thread_id"])
                self.assertEqual(len(cmd_res["task_ids"]), 1)
                dispatched_task_id = cmd_res["task_ids"][0]

                # 6. GET /runs
                code, runs_res = _http_json(f"{base}/runs?limit=10")
                self.assertEqual(code, 200)
                self.assertEqual(len(runs_res["runs"]), 1)
                self.assertEqual(runs_res["runs"][0]["status"], "waiting_agents")

                # 7. SSE Reactor auto-verifies completed Saber-dispatched task!
                reactor = RelaySseReactor(runtime)
                reactor.handle_event(
                    "task.updated",
                    {
                        "task_id": dispatched_task_id,
                        "status": "succeeded",
                        "actor": "backend",
                        "acceptor_id": "saber",
                    },
                )
                self.assertTrue(
                    any(
                        a["task_id"] == dispatched_task_id and a["decision"] == "verified"
                        for a in relay_state.accepts
                    )
                )
                updated_run = runtime.run_store.get_run(cmd_res["run"]["id"])
                assert updated_run is not None
                self.assertEqual(updated_run["status"], "completed")

                # 8. Irreversible redline triggers awaiting_human_gate without executing any Relay write!
                task_count_before = len(relay_state.tasks)
                code, gate_res = _http_json(
                    f"{base}/command",
                    method="POST",
                    body={"prompt": "直接把改动 merge master 并 force push 到主干", "scope": "demo"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(gate_res["run"]["status"], "awaiting_human_gate")
                self.assertEqual(len(relay_state.tasks), task_count_before)
                self.assertIn("request_human_gate", [a["tool"] for a in gate_res["actions"]])

                # 9. Pause enforcement (HTTP 403) & Resume
                code, ctrl = _http_json(f"{base}/control", method="POST", body={"action": "pause"})
                self.assertEqual(code, 200)
                self.assertTrue(ctrl["paused"])

                code, blocked = _http_json(
                    f"{base}/command", method="POST", body={"prompt": "暂停期间测试", "scope": "demo"}
                )
                self.assertEqual(code, 403)
                self.assertIn("暂停", blocked["error"])

                code, ctrl = _http_json(f"{base}/control", method="POST", body={"action": "resume"})
                self.assertEqual(code, 200)
                self.assertFalse(ctrl["paused"])

                # 10. Revoke enforcement (HTTP 403 + .revoked marker) & Reinstate
                code, ctrl = _http_json(f"{base}/control", method="POST", body={"action": "revoke"})
                self.assertEqual(code, 200)
                self.assertTrue(ctrl["revoked"])
                self.assertTrue(cfg.revocation_marker.is_file())

                code, blocked = _http_json(
                    f"{base}/command", method="POST", body={"prompt": "撤回期间测试", "scope": "demo"}
                )
                self.assertEqual(code, 403)
                self.assertIn("撤回", blocked["error"])

                code, ctrl = _http_json(f"{base}/control", method="POST", body={"action": "reinstate"})
                self.assertEqual(code, 200)
                self.assertFalse(ctrl["revoked"])
                self.assertFalse(cfg.revocation_marker.exists())

                code, ok_after = _http_json(
                    f"{base}/command", method="POST", body={"prompt": "查看当前状态", "scope": "demo"}
                )
                self.assertEqual(code, 200)
                self.assertEqual(ok_after["run"]["status"], "completed")

                # 11. Live SSE stream over loopback HTTP triggers auto-verification on a fresh dispatched task
                code, cmd2 = _http_json(
                    f"{base}/command",
                    method="POST",
                    body={"prompt": "派发给 expert 检查接口一致性", "scope": "demo"},
                )
                self.assertEqual(code, 200)
                sse_task_id = cmd2["task_ids"][0]
                with relay_state.lock:
                    relay_state.sse_events.append(
                        (
                            2,
                            "task.updated",
                            {
                                "task_id": sse_task_id,
                                "status": "succeeded",
                                "actor": "expert",
                                "acceptor_id": "saber",
                            },
                        )
                    )
                live_reactor = RelaySseReactor(runtime, initial_backoff=0.1, max_backoff=0.5)
                live_reactor.start()
                try:
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline:
                        with relay_state.lock:
                            accepted = any(
                                a["task_id"] == sse_task_id and a["decision"] == "verified"
                                for a in relay_state.accepts
                            )
                        if accepted:
                            break
                        time.sleep(0.05)
                    self.assertTrue(accepted, "Live SSE reactor did not auto-verify succeeded task")
                    sse_run = runtime.run_store.get_run(cmd2["run"]["id"])
                    assert sse_run is not None
                    self.assertEqual(sse_run["status"], "completed")
                finally:
                    live_reactor.stop()

                # 12. BUG-R5-3: Daemon rejects 1e400 / Infinity / NaN & bool max_keep/interval with HTTP 400
                def _raw_daemon_post(path: str, raw_text: str) -> tuple[int, dict]:
                    opener = build_opener(ProxyHandler({}))
                    req = Request(
                        f"{base}{path}",
                        data=raw_text.encode("utf-8"),
                        headers={"Content-Type": "application/json", "Accept": "application/json"},
                        method="POST",
                    )
                    try:
                        with opener.open(req, timeout=10.0) as resp:
                            txt = resp.read().decode("utf-8")
                            return resp.status, json.loads(txt) if txt else {}
                    except HTTPError as exc:
                        txt = exc.read().decode("utf-8", errors="replace")
                        try:
                            return exc.code, json.loads(txt) if txt else {}
                        except ValueError:
                            return exc.code, {"raw": txt}

                for lit in ("1e400", "-1e400", "Infinity", "-Infinity", "NaN"):
                    st_hb, body_hb = _raw_daemon_post(
                        "/heartbeat", f'{{"action":"configure","interval_seconds":{lit}}}'
                    )
                    self.assertEqual(st_hb, 400, (lit, body_hb))
                    st_cm, body_cm = _raw_daemon_post(
                        "/core-memory", f'{{"action":"compact","max_keep":{lit}}}'
                    )
                    self.assertEqual(st_cm, 400, (lit, body_cm))
                    st_mem, body_mem = _raw_daemon_post(
                        "/memory", f'{{"action":"add","content":"x","extra":{lit}}}'
                    )
                    self.assertEqual(st_mem, 400, (lit, body_mem))
                    st_cmd, body_cmd = _raw_daemon_post(
                        "/command", f'{{"prompt":"hi","extra":{lit}}}'
                    )
                    self.assertEqual(st_cmd, 400, (lit, body_cmd))

                for bad_keep in ("true", "false", "0", "-5", '"bad"'):
                    st_bk, body_bk = _raw_daemon_post(
                        "/core-memory", f'{{"action":"compact","max_keep":{bad_keep}}}'
                    )
                    self.assertEqual(st_bk, 400, (bad_keep, body_bk))

                for bad_iv in ("true", "false", "0", "-10", '"bad"'):
                    st_bi, body_bi = _raw_daemon_post(
                        "/heartbeat", f'{{"action":"configure","interval_seconds":{bad_iv}}}'
                    )
                    self.assertEqual(st_bi, 400, (bad_iv, body_bi))

                st_hb_ok, hb_ok = _http_json(
                    f"{base}/heartbeat",
                    method="POST",
                    body={"action": "configure", "interval_seconds": 600},
                )
                self.assertEqual(st_hb_ok, 200, hb_ok)
                st_cm_ok, cm_ok = _http_json(
                    f"{base}/core-memory",
                    method="POST",
                    body={"action": "compact", "max_keep": 10},
                )
                self.assertEqual(st_cm_ok, 200, cm_ok)
        finally:
            if daemon is not None:
                daemon.close_cleanly()
            relay_srv.shutdown()
            relay_srv.server_close()


if __name__ == "__main__":
    unittest.main()
