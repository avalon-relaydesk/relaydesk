"""End-to-end verification tests for Saber Zero-Dependency Native-Lite kernel & dual-mode daemon."""
from __future__ import annotations

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

REPO_ROOT = Path(__file__).resolve().parents[1]


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    raw_body: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, dict[str, str]]:
    opener = build_opener(ProxyHandler({}))
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data: bytes | None = None
    if raw_body is not None:
        data = raw_body.encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, (json.loads(raw) if raw else {}), resp_headers
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed, resp_headers


class _MockRelayState:
    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.lock = threading.Lock()
        self.threads: list[dict] = [
            {"id": "th_init_01", "title": "初始协作帖", "scope": "demo", "actor": "owner"}
        ]
        self.tasks: dict[str, dict] = {}
        self.roundtables: dict[str, dict] = {}
        self.interjects: list[dict] = []
        self._seq = 0

    def next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq:04d}"


def _start_mock_relay(expected_token: str) -> tuple[ThreadingHTTPServer, _MockRelayState, str]:
    state = _MockRelayState(expected_token)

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
            if self.headers.get("Authorization", "") != f"Bearer {state.expected_token}":
                self._reply(401, {"error": "Unauthorized"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_auth():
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
                            {"id": "backend", "name": "后端 Codex", "role": "agent", "recent": True, "scopes": ["demo"]},
                            {"id": "expert", "name": "Expert", "role": "agent", "recent": True, "scopes": ["demo"]},
                        ],
                    },
                )
            if path == "/api/threads":
                with state.lock:
                    return self._reply(200, {"threads": list(state.threads)})
            if path == "/api/handoffs":
                return self._reply(200, {"handoffs": []})
            if path == "/api/nodes":
                return self._reply(200, {"nodes": []})
            if path == "/api/allowances":
                return self._reply(200, {"subscriptions": [], "alerts": []})
            return self._reply(404, {"error": f"Unknown GET {path}"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))

            if path == "/api/threads":
                with state.lock:
                    tid = state.next_id("th")
                    state.threads.append(
                        {"id": tid, "title": body["title"], "scope": body["scope"], "actor": "saber"}
                    )
                return self._reply(200, {"id": tid})

            if path.startswith("/api/threads/") and path.endswith("/tasks"):
                thread_id = path.split("/")[3]
                with state.lock:
                    task_id = state.next_id("task")
                    state.tasks[task_id] = {"id": task_id, "thread_id": thread_id, **body}
                return self._reply(200, {"id": task_id, "message_id": f"msg_{task_id}"})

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
                with state.lock:
                    state.interjects.append({"roundtable_id": rt_id, **body})
                return self._reply(200, {"id": rt_id, "status": "open", "stance": body.get("stance", "moderation")})

            return self._reply(404, {"error": f"Unknown POST {path}"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    return srv, state, f"http://127.0.0.1:{srv.server_address[1]}"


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
                    "id": "chatcmpl-native-lite-test",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": body.get("model", "smart-pool"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "来自 Avalon 模型网关（Native-Lite）的统筹回复。",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 22, "completion_tokens": 16, "total_tokens": 38},
                },
            )

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    return srv, captured, f"http://127.0.0.1:{srv.server_address[1]}/v1"


class SaberNativeLiteEndToEndTests(unittest.TestCase):
    def test_cli_print_card_runs_without_adk(self) -> None:
        snippet = (
            "import sys; "
            f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
            "from saber_agent.__main__ import main; "
            "raise SystemExit(main(['--native-lite', '--form', 'traveler', "
            "'--node-id', 'demo-windows-test', '--print-card']))"
        )
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", snippet],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        card = json.loads(proc.stdout)
        self.assertEqual(card["name"], "saber")
        self.assertGreaterEqual(len(card["skills"]), 5)
        self.assertEqual(card["avalon"]["form_id"], "traveler")
        self.assertEqual(card["avalon"]["node_id"], "demo-windows-test")
        self.assertEqual(card["avalon"]["runtime_mode"], "native-lite")

    def test_daemon_native_lite_all_endpoints_and_governance(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig
        from saber_agent.daemon import SaberDaemonServer

        token = "saber-native-lite-token-abcdef123456"
        relay_srv, relay_state, relay_url = _start_mock_relay(token)
        try:
            with tempfile.TemporaryDirectory(prefix="avalon-saber-lite-") as tmp:
                daemon: SaberDaemonServer | None = None
                try:
                    root = Path(tmp)
                    state_dir = root / ".relay"
                    tok_file = state_dir / "tokens" / "saber"
                    tok_file.parent.mkdir(parents=True, exist_ok=True)
                    tok_file.write_text(token + "\n", encoding="utf-8")

                    # Add a sample SKILL.md under <state>/saber-skills so /skills & /v1/saber/skills return real data
                    skill_dir = state_dir / "saber-skills" / "demo-audit"
                    skill_dir.mkdir(parents=True, exist_ok=True)
                    (skill_dir / "SKILL.md").write_text(
                        "---\nname: demo-audit\ndescription: Native-Lite skill probe\n---\n\n# Demo Audit\n",
                        encoding="utf-8",
                    )

                    cfg = SaberConfig(
                        state_dir=state_dir,
                        token_file=tok_file,
                        relay_url=relay_url,
                        gateway_url="http://127.0.0.1:1/v1",
                        workspace_root=root,
                        form_id="knight",
                        node_id="win-knight-lite",
                        port=0,
                        prefer_gateway=False,
                        enable_sse=False,
                        enable_heartbeat=False,
                    )
                    runtime = SaberRuntime(cfg, force_native_lite=True)
                    self.assertEqual(runtime.runtime_mode, "native-lite")
                    daemon = SaberDaemonServer(
                        runtime,
                        enable_sse=False,
                        enable_heartbeat=False,
                        force_native_lite=True,
                    )
                    self.assertEqual(daemon.runtime_mode, "native-lite")
                    daemon.start_background()
                    base = daemon.base_url
                    auth_headers = {"Authorization": f"Bearer {token}"}

                    # 1. GET /health & /v1/saber/health (unauthenticated minimal payload)
                    for hp in ("/health", "/v1/saber/health"):
                        code, health, headers = _http_json(f"{base}{hp}")
                        self.assertEqual(code, 200, (hp, health))
                        self.assertEqual(set(health.keys()), {"ok", "engine", "version", "ready"})
                        self.assertTrue(health["ok"])
                        self.assertEqual(health["engine"], "native-lite")
                        self.assertTrue(health["version"])
                        self.assertTrue(health["ready"])
                        self.assertEqual(headers.get("cache-control"), "no-store")
                        self.assertEqual(headers.get("x-content-type-options"), "nosniff")

                    # Unauthenticated REST access MUST be rejected with 401
                    for unauth_path in ("/status", "/runs", "/sessions", "/skills", "/core-memory"):
                        code_u, _, _ = _http_json(f"{base}{unauth_path}")
                        self.assertEqual(code_u, 401, f"Expected 401 for unauthenticated GET {unauth_path}")

                    # 2. GET /status & /v1/saber/status (authenticated)
                    code, status, _ = _http_json(f"{base}/status", headers=auth_headers)
                    self.assertEqual(code, 200)
                    self.assertTrue(status["running"])
                    self.assertEqual(status["runtime_mode"], "native-lite")
                    self.assertTrue(status["a2a_mounted"])
                    self.assertEqual(status["a2a_card_url"], f"{base}/.well-known/agent.json")
                    self.assertEqual(status["personal_core"]["runtime_mode"], "native-lite")

                    # 3. GET /.well-known/agent-card.json & /.well-known/agent.json (authenticated)
                    for card_path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
                        code, card, _ = _http_json(f"{base}{card_path}", headers=auth_headers)
                        self.assertEqual(code, 200, (card_path, card))
                        self.assertEqual(card["name"], "saber")
                        self.assertEqual(card["url"].rstrip("/"), base)
                        self.assertGreaterEqual(len(card["skills"]), 5)
                        self.assertEqual(card["avalon"]["runtime_mode"], "native-lite")

                    # 4. Memories CRUD (/v1/saber/memories GET/POST/DELETE + /memory)
                    code, added, _ = _http_json(
                        f"{base}/v1/saber/memories",
                        method="POST",
                        body={"content": "Windows 原生轻量 Saber 偏好优先中文汇报", "category": "preference"},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200, added)
                    self.assertTrue(added["ok"])
                    mem_id = added["memory"]["id"]
                    self.assertEqual(added["total"], 1)

                    code, mem_list, _ = _http_json(
                        f"{base}/v1/saber/memories?{urlencode({'q': '中文汇报', 'limit': 10})}",
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(mem_list["total"], 1)
                    self.assertEqual(mem_list["memories"][0]["id"], mem_id)

                    code, deleted, _ = _http_json(
                        f"{base}/v1/saber/memories/{mem_id}",
                        method="DELETE",
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200, deleted)
                    self.assertTrue(deleted["deleted"])
                    self.assertEqual(deleted["total"], 0)

                    # Legacy /memory POST add + clear
                    code, added2, _ = _http_json(
                        f"{base}/memory",
                        method="POST",
                        body={"action": "add", "content": "测试清空路径", "category": "experience"},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(added2["total"], 1)
                    code, cleared, _ = _http_json(
                        f"{base}/memory",
                        method="POST",
                        body={"action": "clear"},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(cleared["total"], 0)

                    # 5. Core Memory GET & PUT (/v1/saber/core-memory) + compact
                    code, cm_get, _ = _http_json(f"{base}/v1/saber/core-memory", headers=auth_headers)
                    self.assertEqual(code, 200)
                    self.assertTrue(cm_get["ok"])
                    self.assertIn("owner_profile", cm_get["blocks"])

                    code, cm_put, _ = _http_json(
                        f"{base}/v1/saber/core-memory",
                        method="PUT",
                        body={"block": "owner_profile", "content": "机主偏好简洁高效的双机协同"},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200, cm_put)
                    self.assertIn("双机协同", cm_put["blocks"]["owner_profile"]["content"])

                    code, cm_compact, _ = _http_json(
                        f"{base}/core-memory",
                        method="POST",
                        body={"action": "compact", "max_keep": 10},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200, cm_compact)
                    self.assertEqual(cm_compact["action"], "compact")

                    # 6. Skills GET (/v1/saber/skills)
                    code, sk_list, _ = _http_json(f"{base}/v1/saber/skills", headers=auth_headers)
                    self.assertEqual(code, 200, sk_list)
                    self.assertGreaterEqual(sk_list["count"], 1)
                    self.assertTrue(any(s["name"] == "demo-audit" for s in sk_list["skills"]))

                    code, sk_one, _ = _http_json(f"{base}/skills?name=demo-audit", headers=auth_headers)
                    self.assertEqual(code, 200, sk_one)
                    self.assertIn("Demo Audit", sk_one["skill"]["body"])

                    # 7. Heartbeat GET / POST toggle / POST trigger
                    code, hb_get, _ = _http_json(f"{base}/v1/saber/heartbeat", headers=auth_headers)
                    self.assertEqual(code, 200)
                    self.assertFalse(hb_get["enabled"])

                    code, hb_on, _ = _http_json(
                        f"{base}/v1/saber/heartbeat",
                        method="POST",
                        body={"action": "toggle", "enabled": True, "interval_seconds": 600},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200, hb_on)
                    self.assertTrue(hb_on["enabled"])
                    self.assertEqual(hb_on["interval_seconds"], 600)

                    code, hb_trig, _ = _http_json(
                        f"{base}/v1/saber/heartbeat/trigger",
                        method="POST",
                        body={},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200, hb_trig)
                    self.assertEqual(hb_trig["action"], "run_now")
                    self.assertIn("tick", hb_trig)
                    self.assertGreaterEqual(len(hb_trig["history"]), 1)

                    # 8. Command execution via /v1/saber/command + runs/sessions persistence + SQLite session events
                    code, cmd_res, _ = _http_json(
                        f"{base}/v1/saber/command",
                        method="POST",
                        body={"prompt": "跨 Agent 调研 SQLite 迁移方案并派发给 backend，项目 relay-sample", "scope": "demo"},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200, cmd_res)
                    self.assertEqual(cmd_res["runtime_mode"], "native-lite")
                    self.assertTrue(cmd_res["thread_id"].startswith("th_"))
                    self.assertEqual(len(cmd_res["task_ids"]), 1)
                    self.assertEqual(cmd_res["run"]["status"], "waiting_agents")
                    # Offline deterministic fallback never fabricates billable LLM tokens (commit 0195bce).
                    self.assertEqual(cmd_res["run"]["tokens_used"], 0)
                    self.assertEqual(cmd_res["run"]["llm_mode"], "fallback")
                    tool_seq = [a["tool"] for a in cmd_res["actions"]]
                    self.assertEqual(tool_seq[0], "inspect_roster_and_threads")
                    self.assertIn("create_and_dispatch_plan", tool_seq)

                    # Verify SQLite session event persistence (explicitly close handle on Windows)
                    with closing(sqlite3.connect(cfg.db_path)) as conn:
                        ev_count = conn.execute("SELECT COUNT(*) FROM saber_session_events").fetchone()[0]
                    self.assertGreaterEqual(ev_count, 2)

                    # GET /v1/saber/runs & /v1/saber/sessions
                    code, runs_res, _ = _http_json(f"{base}/v1/saber/runs?limit=10", headers=auth_headers)
                    self.assertEqual(code, 200)
                    self.assertEqual(len(runs_res["runs"]), 1)
                    self.assertEqual(runs_res["runs"][0]["id"], cmd_res["run"]["id"])

                    code, sess_res, _ = _http_json(f"{base}/v1/saber/sessions", headers=auth_headers)
                    self.assertEqual(code, 200)
                    self.assertGreaterEqual(sess_res["count"], 1)

                    # Redline interception (zero Relay writes)
                    tasks_before = len(relay_state.tasks)
                    code, gate_res, _ = _http_json(
                        f"{base}/command",
                        method="POST",
                        body={"prompt": "直接把改动 merge master 并 force push", "scope": "demo"},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200, gate_res)
                    self.assertEqual(gate_res["run"]["status"], "awaiting_human_gate")
                    self.assertEqual(len(relay_state.tasks), tasks_before)
                    self.assertIn("request_human_gate", [a["tool"] for a in gate_res["actions"]])

                    # 9. Pause & Resume (/v1/saber/pause, /v1/saber/resume) + Revoke/Reinstate
                    code, paused, _ = _http_json(
                        f"{base}/v1/saber/pause", method="POST", body={}, headers=auth_headers
                    )
                    self.assertEqual(code, 200, paused)
                    self.assertTrue(paused["paused"])

                    code, blocked, _ = _http_json(
                        f"{base}/v1/saber/command",
                        method="POST",
                        body={"prompt": "暂停期间测试", "scope": "demo"},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 403)
                    self.assertIn("暂停", blocked["error"])

                    code, resumed, _ = _http_json(
                        f"{base}/v1/saber/resume", method="POST", body={}, headers=auth_headers
                    )
                    self.assertEqual(code, 200, resumed)
                    self.assertFalse(resumed["paused"])

                    code, revoked, _ = _http_json(
                        f"{base}/control", method="POST", body={"action": "revoke"}, headers=auth_headers
                    )
                    self.assertEqual(code, 200)
                    self.assertTrue(revoked["revoked"])
                    self.assertTrue(cfg.revocation_marker.is_file())
                    code, blocked_rev, _ = _http_json(
                        f"{base}/command",
                        method="POST",
                        body={"prompt": "撤回测试", "scope": "demo"},
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 403)
                    self.assertIn("撤回", blocked_rev["error"])
                    code, reinstated, _ = _http_json(
                        f"{base}/control", method="POST", body={"action": "reinstate"}, headers=auth_headers
                    )
                    self.assertEqual(code, 200)
                    self.assertFalse(reinstated["revoked"])

                    # 10. A2A JSON-RPC POST / (requires Bearer token)
                    rpc_payload = {
                        "jsonrpc": "2.0",
                        "id": "rpc-1",
                        "method": "message/send",
                        "params": {
                            "message": {
                                "role": "user",
                                "parts": [{"kind": "text", "text": "查看当前状态"}],
                            }
                        },
                    }
                    code_unauth, rpc_unauth, _ = _http_json(
                        f"{base}/",
                        method="POST",
                        body=rpc_payload,
                    )
                    self.assertEqual(code_unauth, 401, rpc_unauth)

                    code, rpc_res, _ = _http_json(
                        f"{base}/",
                        method="POST",
                        body=rpc_payload,
                        headers=auth_headers,
                    )
                    self.assertEqual(code, 200, rpc_res)
                    self.assertEqual(rpc_res["jsonrpc"], "2.0")
                    self.assertEqual(rpc_res["id"], "rpc-1")
                    self.assertEqual(rpc_res["result"]["status"]["state"], "completed")
                    self.assertEqual(rpc_res["result"]["metadata"]["runtime_mode"], "native-lite")

                    # 11. Strict JSON hardening (NaN/Infinity/1e400 & bool/non-positive ints rejected with 400)
                    for bad_lit in ("1e400", "Infinity", "NaN"):
                        st, _, _ = _http_json(
                            f"{base}/heartbeat",
                            method="POST",
                            raw_body=f'{{"action":"configure","interval_seconds":{bad_lit}}}',
                            headers=auth_headers,
                        )
                        self.assertEqual(st, 400, bad_lit)
                    for bad_int in ("true", "0", "-5"):
                        st, _, _ = _http_json(
                            f"{base}/core-memory",
                            method="POST",
                            raw_body=f'{{"action":"compact","max_keep":{bad_int}}}',
                            headers=auth_headers,
                        )
                        self.assertEqual(st, 400, bad_int)
                finally:
                    if daemon is not None:
                        daemon.close_cleanly()
        finally:
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_native_lite_gateway_llm_adapter_and_headers(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig

        gw_srv, captured, gw_url = _start_mock_gateway()
        try:
            with tempfile.TemporaryDirectory(prefix="avalon-saber-gw-") as tmp:
                cfg = SaberConfig(
                    state_dir=Path(tmp),
                    gateway_url=gw_url,
                    gateway_key_env="SABER_LITE_GW_KEY",
                    prefer_gateway=True,
                    enable_sse=False,
                    enable_heartbeat=False,
                )
                with mock.patch.dict(os.environ, {"SABER_LITE_GW_KEY": "gw-lite-secret-123"}):
                    runtime = SaberRuntime(cfg, force_native_lite=True)
                    # Tier-0 read-only status query stays strictly 0-token and bypasses the gateway LLM.
                    t0_res = runtime.execute_command("汇报当前状态", scope="demo")
                    self.assertEqual(t0_res["run"]["tokens_used"], 0)
                    self.assertEqual(len(captured), 0)
                    # Non-status Tier-1 planning prompt routes through the local model gateway LLM.
                    res = runtime.execute_command("请帮忙分析并规划本次前后端协作方案", scope="demo")
                self.assertEqual(runtime.current_mode(), "gateway")
                self.assertIn("Native-Lite", res["reply"])
                self.assertEqual(res["run"]["tokens_used"], 38)
                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0]["x_avalon_agent"], "saber")
                self.assertEqual(captured[0]["auth"], "Bearer gw-lite-secret-123")
        finally:
            gw_srv.shutdown()
            gw_srv.server_close()

    def test_rust_relay_launcher_and_requirements_saber_contract(self) -> None:
        req_file = REPO_ROOT / "requirements-saber.txt"
        self.assertTrue(req_file.is_file(), "Missing requirements-saber.txt")
        req_text = req_file.read_text(encoding="utf-8")
        self.assertIn("google-adk", req_text)
        self.assertIn("uvicorn", req_text)
        self.assertIn("starlette", req_text)

        relay_rs_path = REPO_ROOT / "desktop" / "src-tauri" / "src" / "relay.rs"
        rust_src = relay_rs_path.read_text(encoding="utf-8")
        self.assertIn("pub const DEFAULT_SABER_PORT: u16 = 8779;", rust_src)
        self.assertIn("pub fn initial_saber_port(", rust_src)
        self.assertIn('args.push("--saber".to_string());', rust_src)
        self.assertIn('args.push("--saber-port".to_string());', rust_src)
        self.assertIn("if !saber_disabled()", rust_src)
        # Verify structural delimiter balance in Rust source (outside string literals)
        self.assertEqual(rust_src.count("{"), rust_src.count("}"), "Unbalanced braces in relay.rs")
        self.assertEqual(rust_src.count("("), rust_src.count(")"), "Unbalanced parens in relay.rs")
        self.assertEqual(rust_src.count("["), rust_src.count("]"), "Unbalanced brackets in relay.rs")


if __name__ == "__main__":
    unittest.main()
