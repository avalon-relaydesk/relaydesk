"""Comprehensive tests for Avalon v3.0 Layer A ledger seams, SSE scoping, Saber bridge,
roundtable facilitator, bounded worker tasks, handoff coordinator/wake, model gateway budget/revocation,
coordinator MCP tools, and service --saber supervision.
"""
from argparse import Namespace
from contextlib import closing
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from desk import handoff_ledger, roundtable
from desk.admin import init
from desk.handoff_mcp import RelayMCPBridge, TOOL_NAMES, init_actor
from desk.model_gateway import Gateway, Handler as GatewayHandler
from desk.model_plugins import AgentBudgetPlugin, BUILTIN_PLUGINS, PLUGIN_REGISTRY, PluginContext, PluginError, load_plugins
from desk.roundtable_orchestrator import CLI_PROFILES, LocalCLIDriver, MockDriver
from desk.server import Relay
from desk.service import components, render_unit
from desk.store import ACTIONS, Fault, Store, credential_revision
from desk.worker import BOUNDED_TASK_PREFIXES, Catalog, Client, Journal, RemoteError, VersionAdapter, Worker


def _drain_sub(sub):
    events = []
    while True:
        ev = sub.get(timeout=0.04)
        if ev is None:
            break
        events.append(ev)
    return events


def _make_git_repo(base: Path, name="avalon-core") -> Path:
    repo = base / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "relay-fixture.json").write_text(
        json.dumps({"name": name, "version": "3.0.0-alpha"}), encoding="utf-8"
    )
    (repo / "README.md").write_text("# Avalon Core\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_AUTHOR_NAME": "Avalon Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Avalon Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "seed v30 repo"], env=env, check=True)
    return repo


class CoordinatorCharterStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "central.sqlite"
        self.identities = {
            "owner": {"role": "user", "is_owner": True, "scopes": ["demo", "other"]},
            "saber": {
                "role": "agent",
                "coordinator": True,
                "scopes": ["demo"],
                "token_hash": hashlib.sha256(b"saber-tok").hexdigest(),
            },
            "backend": {
                "role": "agent",
                "scopes": ["demo", "other"],
                "token_hash": hashlib.sha256(b"backend-tok").hexdigest(),
            },
            "expert": {
                "role": "agent",
                "scopes": ["demo"],
                "can_initiate": True,
                "token_hash": hashlib.sha256(b"expert-tok").hexdigest(),
            },
        }
        self.store = Store(self.db_path, self.identities, lease_seconds=30)

    def _post(self, actor, path, **data):
        data.setdefault("key", uuid.uuid4().hex)
        return self.store.handle(actor, "POST", path, data)

    def test_plan_action_and_coordinator_multi_dispatch_and_redlines(self):
        self.assertIn("plan", ACTIONS)

        # Coordinator can create thread and dispatch multiple root & follow-up tasks without count==0 limit.
        thread_id = self._post("saber", "/api/threads", title="Saber 统筹主题", scope="demo")["id"]
        t1 = self._post(
            "saber",
            f"/api/threads/{thread_id}/tasks",
            target="backend",
            goal="起草 v3.0 架构方案",
            hint="relay-sample",
            context="只读分析与规划",
            acceptance="给出结构化方案",
            action="plan",
            version="saber-plan-v1",
            acceptor_id="saber",
        )
        t2 = self._post(
            "saber",
            f"/api/threads/{thread_id}/tasks",
            target="expert",
            goal="补充安全评审意见",
            hint="relay-sample",
            context="只读分析与规划",
            acceptance="列出风险与缓解措施",
            action="plan",
            version="saber-plan-v1",
            parent_id=t1["message_id"],
            acceptor_id="saber",
        )
        thread = self.store.handle("owner", "GET", f"/api/threads/{thread_id}")
        statuses = {t["id"]: t["status"] for t in thread["tasks"]}
        self.assertEqual(statuses[t1["id"]], "queued")
        self.assertEqual(statuses[t2["id"]], "queued")

        # Worker can claim "plan" task immediately without human approval.
        claimed = self.store.handle("backend", "POST", "/api/claim")["task"]
        self.assertEqual(claimed["id"], t1["id"])
        self.assertEqual(claimed["action"], "plan")

        # Self-acceptance remains forbidden even for coordinator tasks.
        with self.assertRaises(Fault) as self_acc:
            self._post(
                "saber",
                f"/api/threads/{thread_id}/tasks",
                target="backend",
                goal="禁止自我验收",
                hint="relay-sample",
                acceptance="ok",
                action="plan",
                version="saber-plan-v1",
                acceptor_id="backend",
            )
        self.assertEqual(self_acc.exception.status, 400)

        # Release action still requires human owner decision; coordinator CANNOT approve!
        rel = self._post(
            "saber",
            f"/api/threads/{thread_id}/tasks",
            target="backend",
            goal="生产发布",
            hint="relay-sample",
            acceptance="发布通过",
            action="release",
            version="rel-1",
        )
        thread = self.store.handle("owner", "GET", f"/api/threads/{thread_id}")
        rel_task = next(t for t in thread["tasks"] if t["id"] == rel["id"])
        self.assertEqual(rel_task["status"], "decision")
        with self.assertRaises(Fault) as dec_err:
            self._post("saber", f"/api/tasks/{rel['id']}/decision", action="release", version="rel-1", approve=True)
        self.assertEqual(dec_err.exception.status, 403)

        # Out-of-scope thread creation rejected for coordinator.
        with self.assertRaises(Fault) as scope_err:
            self._post("saber", "/api/threads", title="越权范围", scope="other")
        self.assertEqual(scope_err.exception.status, 403)

        # Revoked coordinator immediately receives 403 on create_thread and dispatch!
        rev = credential_revision("saber", self.identities["saber"])
        with closing(self.store._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO persona_revocations(actor, revision, at) VALUES ('saber', ?, '2026-12-06T00:00:00Z')",
                (rev,),
            )
        with self.assertRaises(Fault) as rev_thread:
            self._post("saber", "/api/threads", title="撤回后不可开帖", scope="demo")
        self.assertEqual(rev_thread.exception.status, 403)
        with self.assertRaises(Fault) as rev_disp:
            self._post(
                "saber",
                f"/api/threads/{thread_id}/tasks",
                target="backend",
                goal="撤回后不可派发",
                hint="relay-sample",
                acceptance="ok",
                action="plan",
                version="saber-plan-v1",
            )
        self.assertEqual(rev_disp.exception.status, 403)


class SSEScopingAndSaberBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        init_actor(self.state, "saber", name="Saber 统筹官", location="Linux", scopes=["demo"], coordinator=True)
        init_actor(self.state, "antigravity", name="Antigravity", location="Linux", scopes=["demo"])
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        self.url = f"http://127.0.0.1:{self.relay.server_port}"
        self.owner_tok = (self.state / "tokens/owner").read_text(encoding="utf-8").strip()
        self.saber_tok = (self.state / "tokens/saber").read_text(encoding="utf-8").strip()
        self.backend_tok = (self.state / "tokens/backend").read_text(encoding="utf-8").strip()
        self.expert_tok = (self.state / "tokens/expert").read_text(encoding="utf-8").strip()
        self.owner = Client(self.url, self.owner_tok)
        self.saber = Client(self.url, self.saber_tok)
        self.backend = Client(self.url, self.backend_tok)
        self.expert = Client(self.url, self.expert_tok)

    def _http(self, method, path, body=None, token=None):
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", self.relay.server_port, timeout=5)) as conn:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_sse_events_and_strict_actor_isolation(self):
        bus = self.relay.event_bus
        owner_sub = bus.subscribe(actor="owner", is_owner=True)
        saber_sub = bus.subscribe(actor="saber", is_owner=False)
        backend_sub = bus.subscribe(actor="backend", is_owner=False)
        expert_sub = bus.subscribe(actor="expert", is_owner=False)
        for s in (owner_sub, saber_sub, backend_sub, expert_sub):
            self.addCleanup(s.close)

        # 1. Thread + targeted message + task lifecycle events
        tid = self.saber.call("/api/threads", {"title": "SSE 作用域验证", "scope": "demo", "key": "sse-t1"})["id"]
        self.saber.call(f"/api/threads/{tid}/messages", {"target": "backend", "text": "请准备规划", "key": "sse-m1"})
        task = self.saber.call(f"/api/threads/{tid}/tasks", {
            "target": "backend",
            "goal": "产出架构方案",
            "hint": "relay-sample",
            "acceptance": "给出方案",
            "action": "plan",
            "version": "saber-plan-v1",
            "acceptor_id": "saber",
            "key": "sse-k1",
        })
        task_id = task["id"]
        claimed = self.backend.call(f"/api/tasks/{task_id}/claim", {})["task"]
        self.backend.call(f"/api/tasks/{task_id}/events", {
            "lease": claimed["lease"], "status": "running", "text": "执行中", "key": "sse-e1",
        })
        self.backend.call(f"/api/tasks/{task_id}/events", {
            "lease": claimed["lease"], "status": "succeeded", "text": "方案已完成", "key": "sse-e2",
        })
        self.saber.call(f"/api/tasks/{task_id}/accept", {"decision": "verified", "note": "已验收", "key": "sse-a1"})

        # Also dispatch a release task and decide it to test task.decided
        rel = self.saber.call(f"/api/threads/{tid}/tasks", {
            "target": "backend", "goal": "发布", "hint": "relay-sample", "acceptance": "ok",
            "action": "release", "version": "r1", "key": "sse-k2",
        })
        self.owner.call(f"/api/tasks/{rel['id']}/decision", {
            "action": "release", "version": "r1", "approve": False, "key": "sse-d1",
        })

        # 2. Handoff between owner & backend with coordinator_actor="saber"
        self.owner.call("/api/handoffs", {
            "to_actor": "backend",
            "coordinator_actor": "saber",
            "project": "avalon-core",
            "goal": "同步任务进度",
            "gave": [{"kind": "status", "summary": "已完成初稿"}],
            "withheld": [],
            "key": "sse-ho-1",
        })

        # 3. Roundtable with only backend seated (expert is NOT a participant)
        self.saber.call("/api/roundtables", {
            "topic": "圆桌 SSE 隔离测试",
            "participants": ["backend"],
            "key": "sse-rt-1",
        })

        owner_ev = [e["event"] for e in _drain_sub(owner_sub)]
        saber_ev = [e["event"] for e in _drain_sub(saber_sub)]
        backend_ev = [e["event"] for e in _drain_sub(backend_sub)]
        expert_ev = [e["event"] for e in _drain_sub(expert_sub)]

        for expected in (
            "thread.created", "message.created", "task.created", "task.claimed",
            "task.updated", "task.accepted", "task.decided", "handoff.created", "roundtable.updated",
        ):
            self.assertIn(expected, owner_ev, expected)
            self.assertIn(expected, saber_ev, expected)

        for expected in ("message.created", "task.created", "task.claimed", "task.updated", "task.accepted", "handoff.created", "roundtable.updated"):
            self.assertIn(expected, backend_ev, expected)

        # Non-participant expert MUST NOT see unrelated thread, message, task, handoff, or roundtable events!
        for secret_ev in (
            "thread.created", "message.created", "task.created", "task.claimed",
            "task.updated", "task.accepted", "task.decided", "handoff.created", "roundtable.updated",
        ):
            self.assertNotIn(secret_ev, expert_ev, f"expert should not receive {secret_ev}")

    def test_saber_bridge_offline_live_proxy_and_revoke_kill_switch(self):
        # /api/me feature flag
        me_owner = self.owner.call("/api/me")
        self.assertTrue(me_owner["features"]["saber_commander"])
        me_agent = self.backend.call("/api/me")
        self.assertFalse(me_agent["features"]["saber_commander"])

        # Non-owner forbidden (403); unauthenticated rejected (401)
        self.assertEqual(self._http("GET", "/api/saber/status")[0], 401)
        self.assertEqual(self._http("GET", "/api/saber/status", token=self.backend_tok)[0], 403)
        self.assertEqual(self._http("POST", "/api/saber/command", {"prompt": "hi"}, token=self.saber_tok)[0], 403)

        # Offline graceful fallbacks on unused loopback port
        self.relay.saber_port = 1
        st, offline = self._http("GET", "/api/saber/status", token=self.owner_tok)
        self.assertEqual(st, 200)
        self.assertFalse(offline["running"])
        self.assertEqual(offline["framework"], "google-adk")
        self.assertEqual(offline["mode"], "offline")
        self.assertFalse(offline["revoked"])
        self.assertEqual(offline["a2a_card_url"], "http://127.0.0.1:1/.well-known/agent.json")

        st_runs, runs_off = self._http("GET", "/api/saber/runs?limit=5", token=self.owner_tok)
        self.assertEqual((st_runs, runs_off), (200, {"runs": [], "running": False}))
        st_mem, mem_off = self._http("GET", "/api/saber/memory?limit=10", token=self.owner_tok)
        self.assertEqual((st_mem, mem_off), (200, {"memories": [], "total": 0, "running": False}))
        st_cmd, _ = self._http("POST", "/api/saber/command", {"prompt": "hi"}, token=self.owner_tok)
        self.assertEqual(st_cmd, 503)

        # Live stub Saber sidecar server
        seen_requests = []

        class StubSaberHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                seen_requests.append(("GET", self.path, dict(self.headers.items()), None))
                if self.path == "/status":
                    return self._send(200, {"running": True, "actor": "saber", "framework": "google-adk", "paused": False, "revoked": False})
                if self.path.startswith("/runs"):
                    return self._send(200, {"runs": [{"id": "run-1", "status": "completed"}]})
                if self.path.startswith("/memory"):
                    return self._send(200, {"memories": [{"id": "m1", "content": "偏好中文"}], "total": 1})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                seen_requests.append(("POST", self.path, dict(self.headers.items()), body))
                if self.path == "/command":
                    return self._send(200, {"run": {"id": "run-2"}, "reply": "已统筹", "actions": []})
                if self.path == "/memory":
                    return self._send(200, {"ok": True, "id": "m2"})
                if self.path == "/control":
                    return self._send(200, {"ok": True, "action": body.get("action"), "paused": body.get("action") == "pause"})
                return self._send(404, {"error": "not found"})

        stub = HTTPServer(("127.0.0.1", 0), StubSaberHandler)
        t = threading.Thread(target=stub.serve_forever, daemon=True)
        t.start()
        self.addCleanup(stub.server_close)
        self.addCleanup(stub.shutdown)
        self.relay.saber_port = stub.server_port

        owner_sub = self.relay.event_bus.subscribe(actor="owner", is_owner=True)
        agent_sub = self.relay.event_bus.subscribe(actor="backend", is_owner=False)
        self.addCleanup(owner_sub.close)
        self.addCleanup(agent_sub.close)

        st, live = self._http("GET", "/api/saber/status", token=self.owner_tok)
        self.assertEqual(st, 200)
        self.assertTrue(live["running"])
        # SEC-P0-05 token isolation: Relay authenticates to local Saber :8779 with internal
        # `tokens/saber` Bearer token (never forwarding owner Bearer token or browser Cookie).
        self.assertEqual(seen_requests[-1][2].get("Authorization"), f"Bearer {self.saber_tok}")
        self.assertNotEqual(seen_requests[-1][2].get("Authorization"), f"Bearer {self.owner_tok}")
        self.assertNotIn("Cookie", seen_requests[-1][2])

        st, cmd_res = self._http("POST", "/api/saber/command", {"prompt": "分析项目"}, token=self.owner_tok)
        self.assertEqual(st, 200)
        self.assertEqual(cmd_res["reply"], "已统筹")

        st, runs = self._http("GET", "/api/saber/runs?limit=6", token=self.owner_tok)
        self.assertEqual((st, runs["runs"][0]["id"]), (200, "run-1"))

        st, mem_get = self._http("GET", "/api/saber/memory?limit=30", token=self.owner_tok)
        self.assertEqual((st, mem_get["total"]), (200, 1))

        st, mem_post = self._http("POST", "/api/saber/memory", {"action": "add", "content": "测试记忆"}, token=self.owner_tok)
        self.assertEqual((st, mem_post["ok"]), (200, True))

        st, paused = self._http("POST", "/api/saber/control", {"action": "pause"}, token=self.owner_tok)
        self.assertEqual((st, paused["paused"]), (200, True))

        # Revoke kill-switch: sets persona_revocations, touches .relay/saber.revoked, blocks Saber on Relay & /command!
        st, rev_res = self._http("POST", "/api/saber/control", {"action": "revoke"}, token=self.owner_tok)
        self.assertEqual(st, 200)
        self.assertTrue(rev_res["revoked"])
        self.assertTrue((self.state / "saber.revoked").is_file())
        self.assertEqual(self._http("GET", "/api/me", token=self.saber_tok)[0], 403)
        self.assertEqual(self._http("POST", "/api/saber/command", {"prompt": "should fail"}, token=self.owner_tok)[0], 403)
        st, st_after_rev = self._http("GET", "/api/saber/status", token=self.owner_tok)
        self.assertTrue(st_after_rev["revoked"])

        # Reinstate restores Saber immediately!
        st, rein_res = self._http("POST", "/api/saber/control", {"action": "reinstate"}, token=self.owner_tok)
        self.assertEqual(st, 200)
        self.assertFalse(rein_res["revoked"])
        self.assertFalse((self.state / "saber.revoked").exists())
        self.assertEqual(self._http("GET", "/api/me", token=self.saber_tok)[0], 200)

        # saber.updated is strictly owner-only
        owner_ev = [e["event"] for e in _drain_sub(owner_sub)]
        agent_ev = [e["event"] for e in _drain_sub(agent_sub)]
        self.assertIn("saber.updated", owner_ev)
        self.assertNotIn("saber.updated", agent_ev)


class RoundtableFacilitatorAndCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        init_actor(self.state, "saber", name="Saber 统筹官", location="Linux", scopes=["demo"], coordinator=True)
        init_actor(self.state, "antigravity", name="Antigravity", location="Linux", scopes=["demo"])
        self.repo = _make_git_repo(Path(self.tmp.name), "avalon-core")
        handoff_dir = self.state / "handoff"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        self.catalog_file = handoff_dir / "linux-projects.json"
        self.catalog_file.write_text(
            json.dumps({"projects": [{"scope": "demo", "alias": "avalon-core", "hints": ["core"], "path": str(self.repo)}]}),
            encoding="utf-8",
        )
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        self.url = f"http://127.0.0.1:{self.relay.server_port}"
        self.owner = Client(self.url, (self.state / "tokens/owner").read_text().strip())
        self.saber = Client(self.url, (self.state / "tokens/saber").read_text().strip())
        self.backend = Client(self.url, (self.state / "tokens/backend").read_text().strip())

    def test_saber_facilitates_arbitrates_verifies_orchestrates_and_spawns_batch_but_cannot_conclude(self):
        # Saber creates roundtable as Facilitator
        rt = self.saber.call("/api/roundtables", {
            "topic": "v3.0 统筹圆桌验证",
            "participants": [{"actor": "backend", "seat_role": "engineer"}, {"actor": "antigravity", "seat_role": "architect"}],
            "project_bindings": ["avalon-core"],
            "mode": "autonomous",
            "max_rounds": 2,
            "key": "saber-rt-1",
        })
        rt_id = rt["id"]
        self.assertEqual(rt["moderator"], "saber")

        # Ordinary agent cannot issue arbitration stance
        with self.assertRaises(RemoteError) as bad_arb:
            self.backend.call(f"/api/roundtables/{rt_id}/turns", {
                "text": "试图伪造裁决", "stance": "arbitration", "key": "bad-arb",
            })
        self.assertEqual(bad_arb.exception.status, 403)

        # Saber orchestrates autonomously with MockDriver
        self.relay.roundtable_driver = MockDriver(converge_on_round=1)
        orch = self.saber.call(f"/api/roundtables/{rt_id}/orchestrate", {"max_steps": 4})
        self.assertEqual(orch["stopped_reason"], "consensus")
        self.assertTrue(orch["consensus_reached"])

        # Saber runs allowlisted sandbox verification
        ver = self.saber.call(f"/api/roundtables/{rt_id}/verify", {"command": "git status --short", "key": "saber-v1"})
        self.assertEqual(ver["verification"]["exit_code"], 0)

        # Saber records formal conflict arbitration ruling via interject & turns!
        arb1 = self.saber.call(f"/api/roundtables/{rt_id}/interject", {
            "action": "steer",
            "stance": "arbitration",
            "text": "裁决：采用只读沙箱 + 方案规划任务先行，写盘合并留给机主签收。",
            "key": "saber-arb-1",
        })
        self.assertEqual(arb1["turns"][-1]["stance"], "arbitration")
        arb2 = self.saber.call(f"/api/roundtables/{rt_id}/turns", {
            "stance": "arbitration",
            "text": "补充裁决：由 backend 执行方案规划并由 saber 第三方验收。",
            "key": "saber-arb-2",
        })
        self.assertEqual(arb2["turns"][-1]["stance"], "arbitration")

        # Constitutional redline: Saber CANNOT conclude even its own roundtable (403)!
        with self.assertRaises(RemoteError) as no_conclude:
            self.saber.call(f"/api/roundtables/{rt_id}/conclude", {"decision": "越权代签"})
        self.assertEqual(no_conclude.exception.status, 403)

        # Human owner CAN conclude Saber's roundtable!
        signed = self.owner.call(f"/api/roundtables/{rt_id}/conclude", {
            "decision": "机主确认批准统筹裁决方案",
            "consensus": ["按计划推进"],
        })
        self.assertEqual(signed["status"], "converged")
        self.assertEqual(signed["conclusion"]["signed_by"], "owner")

        # Saber spawns batch dispatch_task -> action='plan', hint='avalon-core', acceptor_id='saber'
        batch = self.saber.call(f"/api/roundtables/{rt_id}/spawn-batch", {
            "key": "saber-batch-1",
            "items": [{
                "kind": "dispatch_task",
                "target": "backend",
                "project": "avalon-core",
                "goal": "输出 Layer A 落地实施清单",
                "acceptance": "包含模块边界与测试验证步骤",
            }],
        })
        self.assertEqual(batch["count"], 1)
        th = self.saber.call(f"/api/threads/{batch['items'][0]['thread_id']}")
        task = th["tasks"][0]
        self.assertEqual(task["action"], "plan")
        self.assertEqual(task["hint"], "avalon-core")
        self.assertEqual(task["acceptor_id"], "saber")
        self.assertEqual(task["status"], "queued")

        # End-to-end: real Worker (codex adapter) executes the spawned plan task, then Saber verifies & accepts!
        journal = Journal(Path(self.tmp.name) / "backend-worker.sqlite", "backend", self.url)
        self.addCleanup(journal.db.close)
        worker = Worker(self.backend, "backend", Catalog(self.catalog_file), journal, VersionAdapter("codex"))
        with patch("desk.discussion.cli_reply", return_value="## 方案规划\n1. 解耦模块\n2. 补齐单测") as mocked_cli:
            self.assertTrue(worker.once())
        self.assertEqual(mocked_cli.call_count, 1)
        th_done = self.saber.call(f"/api/threads/{batch['items'][0]['thread_id']}")
        self.assertEqual(th_done["tasks"][0]["status"], "succeeded")
        self.assertEqual(th_done["tasks"][0]["acceptance_status"], "pending")
        succeeded_msg = [m for m in th_done["messages"] if m["kind"] == "succeeded"][-1]
        self.assertTrue(succeeded_msg["details"]["artifact"].startswith("sha256:"))
        self.assertEqual(succeeded_msg["details"]["artifact_name"], "plan-report.md")

        accepted = self.saber.call(f"/api/tasks/{task['id']}/accept", {
            "decision": "verified", "note": "方案完整，已通过 Saber 验收", "key": "saber-accept-1",
        })
        self.assertEqual(accepted["acceptance_status"], "verified")
        self.assertEqual(accepted["accepted_by"], "saber")

    def test_cli_profiles_hermes_and_agy_argument_passing(self):
        self.assertEqual(
            CLI_PROFILES["hermes"],
            ("hermes", ["-p", "default", "chat", "--query-file", "-", "--oneshot", "--format", "text",
                        "--source", "tool", "--ignore-rules", "--toolsets", "", "--max-turns", "1"]),
        )
        self.assertEqual(
            CLI_PROFILES["agy"],
            ("agy", ["--output-format", "text", "--disable-slash-commands", "--sandbox", "--print-timeout", "120s"]),
        )

        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"stance": "analysis", "text": "只读分析完成", "agree_to_conclude": False}).encode("utf-8"),
                stderr=b"",
            )

        driver = LocalCLIDriver(which_fn=lambda exe: f"/usr/bin/{exe}" if exe in {"agy", "hermes"} else None, runner=fake_run)
        driver.generate_turn(actor="antigravity", seat_role="architect", prompt="测试圆桌提示", context={})
        agy_argv, agy_kw = calls[0]
        if os.name == "nt":
            self.assertEqual(agy_argv[-2:], ["-p", "-"])
            self.assertEqual(agy_kw["input"], "测试圆桌提示".encode("utf-8"))
        else:
            self.assertEqual(agy_argv[-1], "-p=测试圆桌提示")
            self.assertEqual(agy_kw["input"], b"")

        driver.generate_turn(actor="hermes", seat_role="security", prompt="Hermes 提示", context={})
        hermes_argv, hermes_kw = calls[1]
        self.assertIn("--oneshot", hermes_argv)
        self.assertEqual(hermes_kw["input"], "Hermes 提示".encode("utf-8"))


class BoundedWorkerTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "central.sqlite", {
            "owner": {"scopes": ["demo"], "role": "user", "is_owner": True},
            "backend": {"scopes": ["demo"], "role": "agent"},
        }, lease_seconds=5)
        self.repo = self.root / "proj-no-files"
        self.repo.mkdir()
        (self.repo / "relay-fixture.json").write_text(json.dumps({"name": "demo-app", "version": "1.2.3"}), encoding="utf-8")
        cat = self.root / "catalog.json"
        cat.write_text(json.dumps({"projects": [
            {"scope": "demo", "alias": "relay-sample", "hints": ["demo"], "path": str(self.repo)},
        ]}), encoding="utf-8")
        self.catalog = Catalog(cat)
        self.thread_id = self.store.handle("owner", "POST", "/api/threads", {
            "title": "Worker 边界测试", "scope": "demo", "key": "wt-1",
        })["id"]

        class LocalClient:
            def __init__(self, store):
                self.store = store

            def call(self, route, data=None):
                return self.store.handle("backend", "GET" if data is None else "POST", route, data)

        self.client = LocalClient(self.store)

    def _dispatch(self, **overrides):
        body = {
            "target": "backend",
            "goal": "分析登录模块架构并给出迁移方案",
            "hint": "relay-sample",
            "context": "只读调研",
            "acceptance": "输出结构化方案与风险点",
            "action": "plan",
            "version": "saber-plan-v1",
            "key": uuid.uuid4().hex,
        } | overrides
        return self.store.handle("owner", "POST", f"/api/threads/{self.thread_id}/tasks", body)["id"]

    def test_bounded_plan_and_prefix_tasks_execute_while_legacy_v1_and_fixture_stay_guarded(self):
        self.assertEqual(BOUNDED_TASK_PREFIXES, ("roundtable-", "saber-", "readonly-v2"))

        # 1. Fixture adapter STILL rejects "plan" and arbitrary goals even with saber- prefix!
        j_fix = Journal(self.root / "fix.sqlite", "backend", "local")
        self.addCleanup(j_fix.db.close)
        w_fix = Worker(self.client, "backend", self.catalog, j_fix, VersionAdapter("fixture"))
        t_fix_plan = self._dispatch(action="plan", version="saber-plan-v1")
        t_fix_ro = self._dispatch(action="inspect", version="saber-readonly-v1")
        w_fix.once()
        w_fix.once()
        tasks_map = {t["id"]: t["status"] for t in self.store.handle("owner", "GET", f"/api/threads/{self.thread_id}")["tasks"]}
        self.assertEqual(tasks_map[t_fix_plan], "failed")
        self.assertEqual(tasks_map[t_fix_ro], "failed")

        # 2. Real adapter (codex) executes action="plan" AND inspect with roundtable-/saber-/readonly-v2 prefixes!
        j_codex = Journal(self.root / "codex.sqlite", "backend", "local")
        self.addCleanup(j_codex.db.close)
        w_codex = Worker(self.client, "backend", self.catalog, j_codex, VersionAdapter("codex"))
        with closing(self.store._connect()) as conn, conn:
            conn.execute("DELETE FROM worker_owners WHERE actor='backend'")

        t_plan = self._dispatch(action="plan", version="v1")
        t_rt = self._dispatch(action="inspect", version="roundtable-1234abcd")
        t_legacy = self._dispatch(action="inspect", version="v1", goal="非版本目标应仍被拦住")
        with patch("desk.discussion.cli_reply", return_value="方案分析：分层清晰，建议分两阶段实施。"):
            w_codex.once()
            w_codex.once()
            w_codex.once()

        detail = self.store.handle("owner", "GET", f"/api/threads/{self.thread_id}")
        status_by_id = {t["id"]: t["status"] for t in detail["tasks"]}
        self.assertEqual(status_by_id[t_plan], "succeeded")
        self.assertEqual(status_by_id[t_rt], "succeeded")
        self.assertEqual(status_by_id[t_legacy], "failed")

        # Verify SHA-256 artifact checksum matches artifact_body
        plan_msg = next(m for m in detail["messages"] if m["task_id"] == t_plan and m["kind"] == "succeeded")
        body_text = plan_msg["details"]["artifact_body"]
        self.assertEqual(
            plan_msg["details"]["artifact"],
            "sha256:" + hashlib.sha256(body_text.encode("utf-8")).hexdigest(),
        )

        # 3. PRIVATE_MATERIAL in model reply is blocked cleanly (marks task failed)
        t_leak = self._dispatch(action="plan", version="saber-leak-test")
        leaked_path = "/home/" + "alice/secret.key"
        with patch("desk.discussion.cli_reply", return_value=f"泄露了私人路径 {leaked_path}"):
            w_codex.once()
        detail2 = self.store.handle("owner", "GET", f"/api/threads/{self.thread_id}")
        self.assertEqual(next(t for t in detail2["tasks"] if t["id"] == t_leak)["status"], "failed")


class HandoffCoordinatorAndWakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / ".relay"
        self.state.mkdir(parents=True)
        self.store = Store(self.state / "central.sqlite", {
            "owner": {"role": "user", "is_owner": True, "scopes": ["demo"]},
            "saber": {"role": "agent", "coordinator": True, "scopes": ["demo"]},
            "backend": {"role": "agent", "scopes": ["demo"]},
            "frontend": {"role": "agent", "scopes": ["demo"]},
            "expert": {"role": "agent", "scopes": ["demo"]},
        }, state_dir=self.state)

    def test_migration_coordinator_visibility_and_wake_hook(self):
        # Simulate legacy structured_handoffs table WITHOUT coordinator_actor column.
        with closing(self.store._connect()) as conn, conn:
            conn.executescript("""
                CREATE TABLE structured_handoffs (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES threads(id),
                    scope TEXT NOT NULL,
                    project TEXT NOT NULL,
                    from_actor TEXT NOT NULL,
                    to_actor TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    branch TEXT NOT NULL DEFAULT '',
                    commit_ref TEXT NOT NULL DEFAULT '',
                    gave_json TEXT NOT NULL,
                    withheld_json TEXT NOT NULL,
                    next_steps_json TEXT NOT NULL,
                    storage_scope TEXT NOT NULL,
                    status TEXT NOT NULL,
                    lease TEXT,
                    lease_until REAL,
                    archived INTEGER NOT NULL DEFAULT 0,
                    receipt_json TEXT,
                    request_key TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    taken_at TEXT,
                    finished_at TEXT,
                    UNIQUE(from_actor, request_key)
                );
            """)
        handoff_ledger.setup(self.store)
        with closing(self.store._connect()) as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(structured_handoffs)").fetchall()}
        self.assertIn("coordinator_actor", cols)

        # Configure optional wake-targets.json and verify post-commit native_wake.dispatch is invoked!
        handoff_dir = self.state / "handoff"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        session_id = str(uuid.uuid4())
        (handoff_dir / "wake-targets.json").write_text(
            json.dumps({"frontend": {"enabled": True, "project_dir": str(self.tmp.name), "session": session_id}}),
            encoding="utf-8",
        )
        wake_calls = []
        with patch("desk.native_wake.dispatch", side_effect=lambda *a, **kw: (wake_calls.append((a, kw)), "sent")[1]):
            created = handoff_ledger.create_handoff(self.store, "backend", {
                "to_actor": "frontend",
                "coordinator_actor": "saber",
                "project": "avalon-core",
                "goal": "交接前端联调接口",
                "gave": [{"kind": "status", "summary": "API 已就绪"}],
                "withheld": [],
                "key": "ho-coord-1",
            })
        self.assertEqual(created["coordinator_actor"], "saber")
        self.assertEqual(len(wake_calls), 1)
        self.assertEqual(wake_calls[0][0][1], session_id)

        # Coordinator saber can read and list the handoff; unrelated expert is denied (403) and sees empty list!
        fetched = handoff_ledger.get_handoff(self.store, "saber", created["id"])
        self.assertEqual(fetched["id"], created["id"])
        saber_list = handoff_ledger.list_handoffs(self.store, "saber")
        self.assertEqual([h["id"] for h in saber_list["handoffs"]], [created["id"]])

        with self.assertRaises(Fault) as denied:
            handoff_ledger.get_handoff(self.store, "expert", created["id"])
        self.assertEqual(denied.exception.status, 403)
        self.assertEqual(handoff_ledger.list_handoffs(self.store, "expert")["handoffs"], [])


class AgentBudgetGatewayPluginTests(unittest.TestCase):
    def test_plugin_registry_rpm_daily_tokens_and_revocation_cutoff(self):
        self.assertIn("agent_budget", BUILTIN_PLUGINS)
        self.assertIs(PLUGIN_REGISTRY["agent_budget"], AgentBudgetPlugin)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rev_dir = Path(tmp.name)

        plugins = load_plugins([{
            "type": "agent_budget",
            "default_rpm": 10,
            "per_agent_rpm": {"saber": 2},
            "per_agent_daily_tokens": {"saber": 100},
            "revoked_agents": ["banned-bot"],
            "revocation_dir": str(rev_dir),
        }])
        self.assertEqual(len(plugins), 1)
        plugin = plugins[0]
        self.assertIsInstance(plugin, AgentBudgetPlugin)

        # Static revoked agent -> 403
        with self.assertRaises(PluginError) as err_static:
            plugin.before_upstream(PluginContext(protocol="chat", requested_model="m", agent="banned-bot"), {}, {})
        self.assertEqual(err_static.exception.status, 403)

        # 2 requests pass within RPM=2; 3rd within 60s -> 429
        c1 = PluginContext(protocol="chat", requested_model="m", agent="saber")
        c2 = PluginContext(protocol="chat", requested_model="m", agent="saber")
        c3 = PluginContext(protocol="chat", requested_model="m", agent="saber")
        plugin.before_upstream(c1, {}, {})
        plugin.after_response(c1, {"usage": {"prompt_tokens": 30, "completion_tokens": 20}})
        plugin.before_upstream(c2, {}, {})
        plugin.after_response(c2, {"usage": {"prompt_tokens": 30, "completion_tokens": 25}})
        with self.assertRaises(PluginError) as err_budget:
            plugin.before_upstream(c3, {}, {})
        self.assertEqual(err_budget.exception.status, 429)  # daily budget 105 >= 100

        # Separate RPM-only check on another agent
        plugin2 = AgentBudgetPlugin({"per_agent_rpm": {"expert": 1}, "revocation_dir": str(rev_dir)})
        plugin2.before_upstream(PluginContext(protocol="chat", requested_model="m", agent="expert"), {}, {})
        with self.assertRaises(PluginError) as err_rpm:
            plugin2.before_upstream(PluginContext(protocol="chat", requested_model="m", agent="expert"), {}, {})
        self.assertEqual(err_rpm.exception.status, 429)

        # Live file-based revocation marker immediately cuts off saber with 403 through real Gateway HTTP!
        class StubUpstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                raw = json.dumps({
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "model": "upstream-m",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        upstream = HTTPServer(("127.0.0.1", 0), StubUpstream)
        ut = threading.Thread(target=upstream.serve_forever, daemon=True)
        ut.start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)

        gw_key = "test-gateway-key-0123456789abcdef"
        env = {
            "RELAYDESK_MODEL_KEY": gw_key,
            "UPSTREAM_URL": f"http://127.0.0.1:{upstream.server_port}/v1",
        }
        gw = Gateway({
            "models": {
                "smart-pool": {"model": "upstream-m", "base_url_env": "UPSTREAM_URL", "protocols": ["chat"]},
            },
            "plugins": [{
                "type": "agent_budget",
                "per_agent_rpm": {"saber": 10},
                "per_agent_daily_tokens": {"saber": 1000},
                "revocation_dir": str(rev_dir),
            }],
        }, env)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler)
        srv.gateway = gw
        st = threading.Thread(target=srv.serve_forever, daemon=True)
        st.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def call_gw():
            body = json.dumps({"model": "smart-pool", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
            with closing(HTTPConnection("127.0.0.1", srv.server_port, timeout=5)) as conn:
                conn.request("POST", "/v1/chat/completions", body=body, headers={
                    "Authorization": "Bearer " + gw_key,
                    "Content-Type": "application/json",
                    "X-Avalon-Agent": "saber",
                })
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))

        code_ok, _ = call_gw()
        self.assertEqual(code_ok, 200)

        # Touch saber.revoked -> immediate HTTP 403!
        (rev_dir / "saber.revoked").write_text("revoked\n", encoding="utf-8")
        code_rev, err_body = call_gw()
        self.assertEqual(code_rev, 403)
        self.assertEqual(err_body["error"]["type"], "permission_error")


class CoordinatorMCPAndServiceSaberTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        init_actor(self.state, "saber", name="Saber 统筹官", location="Linux", scopes=["demo"], coordinator=True)
        self.repo = _make_git_repo(Path(self.tmp.name), "avalon-core")
        handoff_dir = self.state / "handoff"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        (handoff_dir / "linux-projects.json").write_text(
            json.dumps({"projects": [{"scope": "demo", "alias": "avalon-core", "path": str(self.repo)}]}),
            encoding="utf-8",
        )
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.relay.roundtable_driver = MockDriver(converge_on_round=1)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        self.url = f"http://127.0.0.1:{self.relay.server_port}"

    def test_coordinator_mcp_tools_end_to_end(self):
        expected_tools = {
            "relay_list_members", "relay_list_threads", "relay_create_thread",
            "relay_dispatch_task", "relay_accept_task",
            "roundtable_create", "roundtable_orchestrate", "roundtable_verify", "roundtable_spawn_batch",
        }
        self.assertTrue(expected_tools <= TOOL_NAMES)

        saber_bridge = RelayMCPBridge(self.url, (self.state / "tokens/saber").read_text().strip(), "saber")
        backend = Client(self.url, (self.state / "tokens/backend").read_text().strip())

        members_res = saber_bridge.call("relay_list_members", {})
        self.assertTrue(any(m["id"] == "saber" and m.get("coordinator") for m in members_res["members"]))

        th = saber_bridge.call("relay_create_thread", {"title": "MCP 统筹原帖", "scope": "demo"})
        threads = saber_bridge.call("relay_list_threads", {"scope": "demo"})["threads"]
        self.assertTrue(any(t["id"] == th["id"] for t in threads))

        dispatched = saber_bridge.call("relay_dispatch_task", {
            "thread_id": th["id"],
            "target": "backend",
            "goal": "通过 MCP 派发规划任务",
            "acceptor_id": "saber",
        })
        claimed = backend.call(f"/api/tasks/{dispatched['id']}/claim", {})["task"]
        backend.call(f"/api/tasks/{dispatched['id']}/events", {"lease": claimed["lease"], "status": "running", "text": "进行中", "key": "m-r"})
        backend.call(f"/api/tasks/{dispatched['id']}/events", {"lease": claimed["lease"], "status": "succeeded", "text": "已完成", "key": "m-s"})
        acc = saber_bridge.call("relay_accept_task", {"task_id": dispatched["id"], "decision": "verified", "note": "MCP 验收通过"})
        self.assertEqual(acc["acceptance_status"], "verified")

        rt = saber_bridge.call("roundtable_create", {
            "topic": "MCP 统筹圆桌",
            "participants": ["backend"],
            "project_bindings": ["avalon-core"],
            "mode": "autonomous",
        })
        ver = saber_bridge.call("roundtable_verify", {"roundtable_id": rt["id"], "command": "git status --short"})
        self.assertEqual(ver["verification"]["exit_code"], 0)
        orch = saber_bridge.call("roundtable_orchestrate", {"roundtable_id": rt["id"], "max_steps": 2})
        self.assertEqual(orch["stopped_reason"], "consensus")
        batch = saber_bridge.call("roundtable_spawn_batch", {
            "roundtable_id": rt["id"],
            "items": [{"kind": "dispatch_task", "target": "backend", "project": "avalon-core", "goal": "执行圆桌结论"}],
        })
        self.assertEqual(batch["count"], 1)

    def test_service_saber_components_and_unit_rendering(self):
        custom_py = Path(sys.executable)
        args = Namespace(
            state=Path("/tmp/avalon-state"),
            catalog=Path("/tmp/catalog.json"),
            port=8765,
            pair=False,
            feishu_config=None,
            worker=["backend=codex"],
            worker_catalog=[],
            model_gateway_config=Path("/tmp/models.json"),
            model_gateway_port=8771,
            mcp_http_port=8775,
            saber=True,
            saber_port=8779,
            saber_python=custom_py,
        )
        progs = components(args)
        self.assertIn("saber", progs)
        self.assertEqual(progs["saber"][0], str(custom_py))
        self.assertIn("saber_agent", progs["saber"])
        self.assertIn("8779", progs["saber"])
        self.assertIn("http://127.0.0.1:8775/mcp", progs["saber"])
        self.assertIn("http://127.0.0.1:8771/v1", progs["saber"])

        unit = render_unit(args)
        self.assertIn('"--saber" "--saber-port" "8779"', unit)
        self.assertIn('"--saber-python"', unit)

        # Fallback to .saber-venv/bin/python or sys.executable when saber_python is None
        args.saber_python = None
        progs_default = components(args)
        self.assertTrue(Path(progs_default["saber"][0]).name.startswith("python"))

        # Port collision with relay / gateway / mcp-http rejected cleanly
        for bad_port in (8765, 8771, 8775, 0, 70000):
            args.saber_port = bad_port
            with self.assertRaises(ValueError):
                components(args)

        # CLI `unit` rendering MUST preserve venv symlink path without dereferencing to /usr/bin/python3.x
        import io
        from contextlib import redirect_stdout
        from desk.service import main as service_main

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cat = td_path / "catalog.json"
            cat.write_text('{"projects":[]}', encoding="utf-8")
            venv_bin = td_path / ".saber-venv" / "bin"
            venv_bin.mkdir(parents=True)
            venv_py = venv_bin / "python"
            try:
                venv_py.symlink_to(Path(sys.executable))
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    return
                raise
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = service_main([
                    "unit",
                    "--state", str(td_path / "state"),
                    "--catalog", str(cat),
                    "--saber",
                    "--saber-port", "8779",
                    "--saber-python", str(venv_py),
                ])
            self.assertEqual(rc, 0)
            self.assertIn(str(venv_py), buf.getvalue())


if __name__ == "__main__":
    unittest.main()
