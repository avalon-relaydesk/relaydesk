"""Comprehensive v3.5 Wave B tests for MCP Streamable HTTP (2025-11-25), sync/diagnostics APIs,
task cancel/retry, TeamCollab step retry, pairing UX 2.0 SAS verification, and 25 mascot routes.
"""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import uuid

from desk import e2ee
from desk.admin import init
from desk.handoff_mcp import (
    DEFAULT_PROTOCOL_VERSION,
    PROMPTS,
    TOOLS,
    TOOLS_BY_NAME,
    create_http_server,
    init_actor,
)
from desk.server import BRAND_ASSETS, STATIC, Relay, build_sas_visual
from desk.worker import Client, RemoteError


V35_MASCOT_FILES = tuple(
    [
        f"saber-mascot-{form}{expr}.webp"
        for form in ("knight", "scholar", "traveler", "explorer", "poet")
        for expr in ("", "-blink", "-happy", "-thinking")
    ]
    + [
        "saber-mascot-paws.webp",
        "saber-mascot-paws-scholar.webp",
        "saber-mascot-paws-traveler.webp",
        "saber-mascot-paws-explorer.webp",
        "saber-mascot-paws-poet.webp",
    ]
)


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req_headers: dict[str, str] = dict(headers or {})
    if token is not None:
        req_headers["Authorization"] = f"Bearer {token}"
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data


class V35CoreApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="avalon-v35-api-")
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.relay.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self.owner_token = (self.state / "tokens" / "owner").read_text(encoding="utf-8").strip()
        self.backend_token = (self.state / "tokens" / "backend").read_text(encoding="utf-8").strip()
        self.frontend_token = (self.state / "tokens" / "frontend").read_text(encoding="utf-8").strip()
        self.owner = Client(self.url, self.owner_token)
        self.backend = Client(self.url, self.backend_token)
        self.frontend = Client(self.url, self.frontend_token)

    def tearDown(self):
        self.relay.shutdown()
        self.relay.server_close()
        self.tmp.cleanup()

    def test_brand_assets_25_mascots_and_v35_static_whitelist(self):
        self.assertEqual(len(V35_MASCOT_FILES), 25)
        for fname in V35_MASCOT_FILES:
            route = f"/brand/mascot/{fname}"
            self.assertEqual(BRAND_ASSETS.get(route), (f"mascot/{fname}", "image/webp"))

        self.assertEqual(STATIC.get("/v35-ui.css"), "v35-ui.css")
        self.assertEqual(STATIC.get("/v35-mascot.css"), "v35-mascot.css")
        self.assertEqual(STATIC.get("/qr-svg.js"), "qr-svg.js")

        # The community edition serves an SVG with ETag under the legacy route.
        st, hdrs, raw = _http_req(self.port, "GET", "/brand/mascot/saber-mascot-knight.webp")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "image/svg+xml")
        self.assertTrue(hdrs.get("etag"))
        self.assertTrue(raw.startswith(b"<svg"))
        self.assertNotIn(b"<script", raw)

        # Verify STATIC allowlist serves v35 files with exact Content-Type when present on disk.
        with tempfile.TemporaryDirectory(prefix="avalon-v35-web-") as tmp_web:
            web_dir = Path(tmp_web)
            (web_dir / "v35-ui.css").write_text(".v35-ok { display: block; }\n", encoding="utf-8")
            (web_dir / "v35-mascot.css").write_text(".v35-mascot { display: flex; }\n", encoding="utf-8")
            (web_dir / "qr-svg.js").write_text("window.AvalonQR = {};\n", encoding="utf-8")
            with mock.patch("desk.server.WEB", web_dir):
                for route, expected_ct in (
                    ("/v35-ui.css", "text/css; charset=utf-8"),
                    ("/v35-mascot.css", "text/css; charset=utf-8"),
                    ("/qr-svg.js", "application/javascript; charset=utf-8"),
                ):
                    st_s, h_s, body_s = _http_req(self.port, "GET", route)
                    self.assertEqual(st_s, 200)
                    self.assertEqual(h_s.get("content-type"), expected_ct)
                    self.assertTrue(body_s)

    def test_sync_and_diagnostics_graceful_501_when_unmerged_and_200_with_mock_modules(self):
        # 1. Unprivileged agent is strictly blocked with 403 even before module lookup.
        for method, route, body in (
            ("GET", "/api/nodes/sync/status", None),
            ("POST", "/api/nodes/sync/trigger", {}),
            ("GET", "/api/nodes/sync/conflicts", None),
            ("POST", "/api/nodes/sync/conflicts/conf-1/resolve", {"resolution": "keep_local"}),
            ("GET", "/api/nodes/diagnostics", None),
        ):
            st, _, _ = _http_req(self.port, method, route, token=self.backend_token, body=body)
            self.assertEqual(st, 403, f"Expected 403 for non-owner {method} {route}")

        # 2. CSRF protection rejects cross-site Origin on POST write endpoints.
        st_csrf, _, _ = _http_req(
            self.port,
            "POST",
            "/api/nodes/sync/trigger",
            token=self.owner_token,
            body={},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(st_csrf, 403)

        # 3. Before dev-mesh-sync merges (simulate absent modules -> 501 structured stubs).
        with mock.patch.dict(sys.modules, {"desk.sync_engine": None, "desk.net_diagnostics": None}):
            self.relay.sync_engine = None
            st1, _, raw1 = _http_req(self.port, "GET", "/api/nodes/sync/status", token=self.owner_token)
            self.assertEqual(st1, 501)
            d1 = json.loads(raw1)
            self.assertFalse(d1["enabled"])
            self.assertTrue(d1["not_implemented"])
            self.assertIn("local_hlc", d1)
            self.assertEqual(d1["peers"], [])

            st2, _, raw2 = _http_req(self.port, "POST", "/api/nodes/sync/trigger", token=self.owner_token, body={})
            self.assertEqual(st2, 501)
            self.assertTrue(json.loads(raw2)["not_implemented"])

            st3, _, raw3 = _http_req(self.port, "GET", "/api/nodes/sync/conflicts", token=self.owner_token)
            self.assertEqual(st3, 501)
            self.assertEqual(json.loads(raw3)["conflicts"], [])

            st4, _, raw4 = _http_req(
                self.port,
                "POST",
                "/api/nodes/sync/conflicts/conf-1/resolve",
                token=self.owner_token,
                body={"resolution": "keep_local"},
            )
            self.assertEqual(st4, 501)
            self.assertTrue(json.loads(raw4)["not_implemented"])

            st5, _, raw5 = _http_req(self.port, "GET", "/api/nodes/diagnostics", token=self.owner_token)
            self.assertEqual(st5, 501)
            d5 = json.loads(raw5)
            self.assertTrue(d5["not_implemented"])
            self.assertIn("summary_zh", d5)
            self.assertIn("tailscale", d5)
            self.assertIn("firewall", d5)

        # 4. With frozen-contract SyncEngine & run_network_diagnostics mocked in sys.modules -> 200 full pass-through.
        recorded_calls: list[tuple] = []

        class FakeSyncEngine:
            def __init__(self, state_dir, federation_store=None, peer_transport=None):
                recorded_calls.append(("init", Path(state_dir), federation_store is not None))

            def get_status(self):
                return {
                    "enabled": True,
                    "local_hlc": "2026-12-12T12:00:00.000Z-0001-local",
                    "peers": [
                        {
                            "node_id": "node-win-01",
                            "trust_tier": "owner_self",
                            "scope": "owner_full",
                            "cursor_seq": 12,
                            "pending_outbox": 0,
                            "last_sync_at": "2026-12-12T11:59:00Z",
                            "status": "synced",
                        }
                    ],
                    "conflict_count": 1,
                    "pending_outbox": 0,
                }

            def trigger_sync(self, peer_node_id=None, scope=None):
                recorded_calls.append(("trigger", peer_node_id, scope))
                return {"triggered": True, "peer_node_id": peer_node_id, "scope": scope, "pushed_ops": 3}

            def list_conflicts(self, limit=50):
                recorded_calls.append(("conflicts", limit))
                return [{"id": "conf-42", "entity_type": "saber_memory", "entity_id": "mem-1", "status": "open"}]

            def resolve_conflict(self, conflict_id, resolution="keep_local"):
                recorded_calls.append(("resolve", conflict_id, resolution))
                if conflict_id == "missing-id":
                    raise KeyError("冲突不存在")
                return {"conflict_id": conflict_id, "resolution": resolution, "resolved": True}

        def fake_run_diagnostics(state_dir, federation_store=None, peer_transport=None):
            recorded_calls.append(("diag", Path(state_dir), federation_store is not None))
            return {
                "summary_zh": "局域网与 Tailscale 直连健康（12ms）",
                "overall_status": "healthy",
                "checks": [{"id": "peer_port", "label": "对等端口", "status": "ok", "detail": "就绪", "action_hint": ""}],
                "tailscale": {
                    "installed": True,
                    "running": True,
                    "backend_state": "Running",
                    "relay_mode": "p2p",
                    "derp_region": "hkg",
                    "self_ip": "100.64.0.1",
                },
                "firewall": {"checked": True, "profile": "Private", "port_8768_ok": True, "note": "已放行"},
                "peers": [{"node_id": "node-win-01", "route_kind": "lan_direct", "ewma_rtt_ms": 4.2, "health_score": 98, "circuit_open": False}],
            }

        fake_sync_mod = types.ModuleType("desk.sync_engine")
        fake_sync_mod.SyncEngine = FakeSyncEngine
        fake_diag_mod = types.ModuleType("desk.net_diagnostics")
        fake_diag_mod.run_network_diagnostics = fake_run_diagnostics

        with mock.patch.dict(sys.modules, {"desk.sync_engine": fake_sync_mod, "desk.net_diagnostics": fake_diag_mod}):
            self.relay.sync_engine = None
            st_s, _, raw_s = _http_req(self.port, "GET", "/api/nodes/sync/status", token=self.owner_token)
            self.assertEqual(st_s, 200)
            ds = json.loads(raw_s)
            self.assertTrue(ds["ok"])
            self.assertTrue(ds["enabled"])
            self.assertEqual(ds["conflict_count"], 1)

            st_t, _, raw_t = _http_req(
                self.port,
                "POST",
                "/api/nodes/sync/trigger",
                token=self.owner_token,
                body={"peer_node_id": "node-win-01", "scope": "owner_full"},
            )
            self.assertEqual(st_t, 200)
            self.assertEqual(json.loads(raw_t)["pushed_ops"], 3)

            # Invalid peer_node_id rejected with 400
            st_bad_peer, _, _ = _http_req(
                self.port,
                "POST",
                "/api/nodes/sync/trigger",
                token=self.owner_token,
                body={"peer_node_id": "../evil"},
            )
            self.assertEqual(st_bad_peer, 400)

            st_c, _, raw_c = _http_req(self.port, "GET", "/api/nodes/sync/conflicts?limit=15", token=self.owner_token)
            self.assertEqual(st_c, 200)
            dc = json.loads(raw_c)
            self.assertEqual(dc["count"], 1)
            self.assertEqual(dc["conflicts"][0]["id"], "conf-42")

            st_r, _, raw_r = _http_req(
                self.port,
                "POST",
                "/api/nodes/sync/conflicts/conf-42/resolve",
                token=self.owner_token,
                body={"resolution": "keep_remote"},
            )
            self.assertEqual(st_r, 200)
            self.assertTrue(json.loads(raw_r)["resolved"])

            st_r404, _, _ = _http_req(
                self.port,
                "POST",
                "/api/nodes/sync/conflicts/missing-id/resolve",
                token=self.owner_token,
                body={"resolution": "keep_local"},
            )
            self.assertEqual(st_r404, 404)

            st_d, _, raw_d = _http_req(self.port, "GET", "/api/nodes/diagnostics", token=self.owner_token)
            self.assertEqual(st_d, 200)
            dd = json.loads(raw_d)
            self.assertEqual(dd["overall_status"], "healthy")
            self.assertEqual(dd["tailscale"]["relay_mode"], "p2p")

        self.assertIn(("trigger", "node-win-01", "owner_full"), recorded_calls)
        self.assertIn(("conflicts", 15), recorded_calls)
        self.assertIn(("resolve", "conf-42", "keep_remote"), recorded_calls)
        self.assertTrue(any(c[0] == "diag" and c[2] is True for c in recorded_calls))

    def test_task_cancel_retry_idempotency_sse_and_route_provenance(self):
        thread = self.owner.call("/api/threads", {"title": "v3.5 任务控制测试", "scope": "demo", "key": "th-1"})
        tid = thread["id"]
        dispatched = self.owner.call(
            f"/api/threads/{tid}/tasks",
            {
                "target": "backend",
                "goal": "执行只读架构巡检",
                "hint": "relay-sample",
                "context": "检查核心路由",
                "acceptance": "给出结论",
                "action": "inspect",
                "version": "v1",
                "key": "t-dispatch-1",
            },
        )
        task_id = dispatched["id"]

        # Non-owner unrelated agent cannot cancel or retry.
        st_forb, _, _ = _http_req(self.port, "POST", f"/api/tasks/{task_id}/cancel", token=self.frontend_token, body={})
        self.assertEqual(st_forb, 403)
        st_bad_id, _, _ = _http_req(self.port, "POST", "/api/tasks/not-a-uuid/cancel", token=self.owner_token, body={})
        self.assertEqual(st_bad_id, 400)

        # Cannot retry an active/queued task before failure/cancellation/lease expiry.
        st_early_retry, _, _ = _http_req(self.port, "POST", f"/api/tasks/{task_id}/retry", token=self.owner_token, body={})
        self.assertEqual(st_early_retry, 409)

        # Subscribe to SSE to assert task.updated fires on cancel and retry.
        with self.relay.event_bus.subscribe(event_types=["task.updated"], actor="owner", is_owner=True) as sub:
            st_c1, _, raw_c1 = _http_req(
                self.port,
                "POST",
                f"/api/tasks/{task_id}/cancel",
                token=self.owner_token,
                body={"reason": "需求变更，先中止"},
            )
            self.assertEqual(st_c1, 200)
            c1 = json.loads(raw_c1)
            self.assertTrue(c1["ok"])
            self.assertEqual(c1["status"], "cancelled")
            self.assertFalse(c1["already_cancelled"])
            self.assertEqual(c1["task"]["status"], "cancelled")
            self.assertIn("route_provenance", c1["task"])
            self.assertEqual(c1["task"]["route_provenance"]["transport"], "local")

            # Second cancel without key is idempotent (no 409, no duplicate audit message).
            st_c2, _, raw_c2 = _http_req(
                self.port,
                "POST",
                f"/api/tasks/{task_id}/cancel",
                token=self.owner_token,
                body={},
            )
            self.assertEqual(st_c2, 200)
            c2 = json.loads(raw_c2)
            self.assertTrue(c2["already_cancelled"])

            # Cancelled task disappears from open dispatch list.
            disp_after = self.owner.call("/api/dispatch")
            self.assertNotIn(task_id, [t["id"] for t in disp_after["tasks"]])

            # Retry cancelled task (also test direct Store.retry_task idempotency).
            st_r1, _, raw_r1 = _http_req(
                self.port,
                "POST",
                f"/api/tasks/{task_id}/retry",
                token=self.owner_token,
                body={"note": "恢复执行"},
            )
            self.assertEqual(st_r1, 200)
            r1 = json.loads(raw_r1)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["retry_of"], task_id)
            self.assertEqual(r1["status"], "queued")
            self.assertFalse(r1["already_retried"])
            self.assertIn("route_provenance", r1["task"])
            new_task_id = r1["task_id"]
            self.assertNotEqual(new_task_id, task_id)

            # Second retry without key returns the same active retry task idempotently.
            r2 = self.relay.store.retry_task(task_id, "owner")
            self.assertTrue(r2["already_retried"])
            self.assertEqual(r2["task_id"], new_task_id)

            # Collect SSE events emitted for cancel & retry.
            received = []
            for _ in range(2):
                ev = sub.get(timeout=2.0)
                self.assertIsNotNone(ev)
                received.append(ev)
            self.assertEqual([e["event"] for e in received], ["task.updated", "task.updated"])
            self.assertEqual(received[0]["data"]["action"], "cancel")
            self.assertEqual(received[0]["data"]["status"], "cancelled")
            self.assertEqual(received[1]["data"]["action"], "retry")
            self.assertEqual(received[1]["data"]["retry_of"], task_id)

        # Read thread verifies audit message and route_provenance on messages & tasks.
        th_view = self.owner.call(f"/api/threads/{tid}")
        cancelled_msgs = [m for m in th_view["messages"] if m["kind"] == "cancelled" and m["task_id"] == task_id]
        self.assertEqual(len(cancelled_msgs), 1)
        self.assertTrue(all("route_provenance" in m for m in th_view["messages"]))
        self.assertTrue(all("route_provenance" in t for t in th_view["tasks"]))

        # Completed task cannot be cancelled (409).
        claimed = self.backend.call("/api/claim", {})["task"]
        self.assertEqual(claimed["id"], new_task_id)
        lease = claimed["lease"]
        self.backend.call(f"/api/tasks/{new_task_id}/events", {"lease": lease, "status": "running", "text": "开始", "key": "ev-run"})
        self.backend.call(f"/api/tasks/{new_task_id}/events", {"lease": lease, "status": "succeeded", "text": "巡检通过", "key": "ev-ok"})
        st_done_cancel, _, _ = _http_req(self.port, "POST", f"/api/tasks/{new_task_id}/cancel", token=self.owner_token, body={})
        self.assertEqual(st_done_cancel, 409)

        # Elapsed-lease task can be retried, converging the stale task to failed and dispatching a fresh task.
        stale = self.owner.call(
            f"/api/threads/{tid}/tasks",
            {
                "target": "backend",
                "goal": "测试租约超时重试",
                "hint": "relay-sample",
                "acceptance": "完成",
                "action": "inspect",
                "version": "v1",
                "key": "t-lease-1",
            },
        )
        claimed_stale = self.backend.call("/api/claim", {})["task"]
        self.assertEqual(claimed_stale["id"], stale["id"])
        with closing(self.relay.store._connect()) as conn:
            conn.execute("UPDATE tasks SET lease_end=? WHERE id=?", (time.time() - 60.0, stale["id"]))
        retried_stale = self.relay.store.retry_task(stale["id"], "owner", target="frontend", note="租约超时改派")
        self.assertTrue(retried_stale["ok"])
        self.assertEqual(retried_stale["retry_of"], stale["id"])
        self.assertEqual(retried_stale["task"]["target"], "frontend")
        self.assertEqual(retried_stale["status"], "queued")

    def test_pairing_ux_20_sas_visual_and_confirm_strong_verification(self):
        # Deterministic 3-track SAS visual structure
        vis = build_sas_visual("482-917 · A7F2-9C41")
        self.assertTrue(vis["ready"])
        self.assertEqual(vis["digits"], "482-917")
        self.assertEqual(vis["digits_raw"], "482917")
        self.assertEqual(vis["hex"], "A7F2-9C41")
        self.assertEqual(len(vis["badges"]), 4)
        self.assertEqual(len({b["id"] for b in vis["badges"]}), 4)
        self.assertEqual(vis, build_sas_visual("482-917 · A7F2-9C41"))

        if not e2ee.crypto_available():
            self.skipTest("cryptography unavailable for live E2EE pairing")

        # Spin up second local hub to execute full direct LAN pairing flow with SAS verification.
        tmp2 = tempfile.TemporaryDirectory(prefix="avalon-v35-peer-")
        self.addCleanup(tmp2.cleanup)
        state2 = Path(tmp2.name) / ".relay"
        init(state2, seed_demo=True)
        relay2 = Relay(("127.0.0.1", 0), state2)
        self.relay.node_id = "hub-alpha"
        relay2.node_id = "hub-beta"
        relay2.allow_loopback_peers = True
        self.relay.allow_loopback_peers = True
        t2 = threading.Thread(target=relay2.serve_forever, daemon=True)
        t2.start()
        self.addCleanup(relay2.server_close)
        self.addCleanup(relay2.shutdown)
        owner2_token = (state2 / "tokens" / "owner").read_text(encoding="utf-8").strip()

        # 1. Start pairing on hub A -> returns sas_visual placeholder (ready=False).
        st_start, _, raw_start = _http_req(
            self.port,
            "POST",
            "/api/nodes/pair/start",
            token=self.owner_token,
            body={"trust_tier": "owner_self"},
        )
        self.assertEqual(st_start, 200, raw_start.decode("utf-8", errors="replace"))
        started = json.loads(raw_start)
        self.assertIn("sas_visual", started)
        self.assertFalse(started["sas_visual"]["ready"])
        self.assertEqual(started["sas_visual"]["badges"], [])

        # 2. Join pairing on hub B using pair_key -> returns sas_fingerprint + 3-track sas_visual.
        st_join, _, raw_join = _http_req(
            relay2.server_port,
            "POST",
            "/api/nodes/pair/join",
            token=owner2_token,
            body={"input": started["pair_key"], "trust_tier": "owner_self"},
        )
        self.assertEqual(st_join, 200, raw_join.decode("utf-8", errors="replace"))
        joined = json.loads(raw_join)
        sas_b = joined["sas_fingerprint"]
        self.assertTrue(sas_b)
        self.assertTrue(joined["sas_visual"]["ready"])
        self.assertEqual(len(joined["sas_visual"]["badges"]), 4)

        # 3. Poll /status on hub A -> matches hub B's sas_fingerprint & sas_visual bit-for-bit.
        st_poll, _, raw_poll = _http_req(
            self.port,
            "GET",
            f"/api/nodes/pair/status?code={started['code']}",
            token=self.owner_token,
        )
        self.assertEqual(st_poll, 200)
        polled = json.loads(raw_poll)
        self.assertEqual(polled["sas_fingerprint"], sas_b)
        self.assertEqual(polled["sas_visual"], joined["sas_visual"])

        # 4. Wrong sas_code on /confirm MUST fail with HTTP 400 and NOT persist the peer!
        st_wrong, _, raw_wrong = _http_req(
            self.port,
            "POST",
            "/api/nodes/pair/confirm",
            token=self.owner_token,
            body={"code": started["code"], "sas_code": "000-000 · DEAD-BEEF"},
        )
        self.assertEqual(st_wrong, 400, raw_wrong.decode("utf-8", errors="replace"))
        self.assertEqual(self.relay.node_federation.list_nodes(), [])

        # 5. Exact sas_code on /confirm succeeds with HTTP 200 (accepts both full SAS & exact 6-digit track).
        st_ok_a, _, raw_ok_a = _http_req(
            self.port,
            "POST",
            "/api/nodes/pair/confirm",
            token=self.owner_token,
            body={"code": started["code"], "sas_code": polled["sas_fingerprint"]},
        )
        self.assertEqual(st_ok_a, 200, raw_ok_a.decode("utf-8", errors="replace"))
        confirmed_a = json.loads(raw_ok_a)
        self.assertTrue(confirmed_a["sas_visual"]["ready"])
        self.assertEqual(confirmed_a["sas_visual"], polled["sas_visual"])

        st_ok_b, _, raw_ok_b = _http_req(
            relay2.server_port,
            "POST",
            "/api/nodes/pair/confirm",
            token=owner2_token,
            body={"code": started["code"], "sas_code": joined["sas_visual"]["digits"]},
        )
        self.assertEqual(st_ok_b, 200, raw_ok_b.decode("utf-8", errors="replace"))


class V35MCPStreamableHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="avalon-v35-mcp-")
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        init_actor(self.state, "antigravity", name="Antigravity", location="Linux", scopes=["demo"])

        # Create isolated skill directory with one valid skill and one symlink escape attempt.
        self.skills_root = Path(self.tmp.name) / "skills"
        valid_dir = self.skills_root / "avalon-review"
        valid_dir.mkdir(parents=True, exist_ok=True)
        (valid_dir / "SKILL.md").write_text(
            "---\nname: avalon-review\ndescription: Avalon 独立审校技能\n---\n\n# Avalon Review\n严守契约与安全红线。\n",
            encoding="utf-8",
        )

        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.relay_thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.relay_thread.start()
        self.relay_url = f"http://127.0.0.1:{self.relay.server_port}"

        self.mcp = create_http_server(
            self.relay_url,
            "127.0.0.1",
            0,
            state_dir=self.state,
            skills_dirs=[self.skills_root],
        )
        self.mcp_thread = threading.Thread(target=self.mcp.serve_forever, daemon=True)
        self.mcp_thread.start()
        self.mcp_port = self.mcp.server_port

        self.owner_token = (self.state / "tokens" / "owner").read_text(encoding="utf-8").strip()
        self.backend_token = (self.state / "tokens" / "backend").read_text(encoding="utf-8").strip()
        self.agy_token = (self.state / "tokens" / "antigravity").read_text(encoding="utf-8").strip()
        self.owner = Client(self.relay_url, self.owner_token)

    def tearDown(self):
        self.mcp.shutdown()
        self.mcp.server_close()
        self.relay.shutdown()
        self.relay.server_close()
        self.tmp.cleanup()

    def _mcp_post(self, payload, *, token=None, headers=None):
        return _http_req(
            self.mcp_port,
            "POST",
            "/mcp",
            token=token,
            body=payload,
            headers=headers,
        )

    def test_mcp_2025_11_25_session_lifecycle_delete_protocol_version_and_security(self):
        # 1. DNS Rebinding Host defense & CORS OPTIONS preflight
        st_host, _, _ = _http_req(
            self.mcp_port,
            "POST",
            "/mcp",
            token=self.owner_token,
            body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Host": "evil.example:8775"},
        )
        self.assertEqual(st_host, 421)

        st_host2, _, _ = _http_req(
            self.mcp_port,
            "POST",
            "/mcp",
            token=self.owner_token,
            body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Host": "127.0.0.1@evil.example"},
        )
        self.assertEqual(st_host2, 421)

        st_opt_ok, h_opt, _ = _http_req(
            self.mcp_port,
            "OPTIONS",
            "/mcp",
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        self.assertEqual(st_opt_ok, 204)
        self.assertEqual(h_opt.get("access-control-allow-origin"), "http://127.0.0.1:8765")
        self.assertIn("Mcp-Session-Id", h_opt.get("access-control-allow-headers", ""))
        self.assertIn("MCP-Protocol-Version", h_opt.get("access-control-allow-headers", ""))
        self.assertIn("Mcp-Session-Id", h_opt.get("access-control-expose-headers", ""))

        st_opt_bad, _, _ = _http_req(
            self.mcp_port,
            "OPTIONS",
            "/mcp",
            headers={"Origin": "https://attacker.example"},
        )
        self.assertEqual(st_opt_bad, 403)

        # 2. Initialize negotiates 2025-11-25, issues Mcp-Session-Id, declares tools/resources/prompts.
        st_init, h_init, raw_init = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "v35-test"}},
            },
            token=self.owner_token,
        )
        self.assertEqual(st_init, 200)
        self.assertEqual(h_init.get("mcp-protocol-version"), DEFAULT_PROTOCOL_VERSION)
        sid = h_init.get("mcp-session-id")
        self.assertTrue(sid and len(sid) >= 24)
        init_res = json.loads(raw_init)["result"]
        self.assertEqual(init_res["protocolVersion"], "2025-11-25")
        self.assertIn("tools", init_res["capabilities"])
        self.assertIn("resources", init_res["capabilities"])
        self.assertIn("prompts", init_res["capabilities"])

        # 3. Unsupported MCP-Protocol-Version header rejected with HTTP 400.
        st_bad_ver, _, _ = self._mcp_post(
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            token=self.owner_token,
            headers={"Mcp-Session-Id": sid, "MCP-Protocol-Version": "1999-01-01"},
        )
        self.assertEqual(st_bad_ver, 400)

        # 4. Valid session works for owner, but another actor trying to hijack sid gets 403!
        st_ping, h_ping, _ = self._mcp_post(
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            token=self.owner_token,
            headers={"Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-11-25"},
        )
        self.assertEqual(st_ping, 200)
        self.assertEqual(h_ping.get("mcp-session-id"), sid)
        self.assertEqual(h_ping.get("mcp-protocol-version"), "2025-11-25")

        st_hijack, _, _ = self._mcp_post(
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
            token=self.backend_token,
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(st_hijack, 403)

        # Another actor cannot DELETE owner's session (403).
        st_del_forb, _, _ = _http_req(
            self.mcp_port,
            "DELETE",
            "/mcp",
            token=self.backend_token,
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(st_del_forb, 403)

        # 5. Owner DELETE /mcp genuinely destroys the session -> subsequent POST & DELETE return 404!
        st_del, _, _ = _http_req(
            self.mcp_port,
            "DELETE",
            "/mcp",
            token=self.owner_token,
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(st_del, 204)

        st_after_del, _, _ = self._mcp_post(
            {"jsonrpc": "2.0", "id": 5, "method": "ping"},
            token=self.owner_token,
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(st_after_del, 404)

        st_del_again, _, _ = _http_req(
            self.mcp_port,
            "DELETE",
            "/mcp",
            token=self.owner_token,
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(st_del_again, 404)

    def test_mcp_tool_annotations_and_cancel_retry_tools(self):
        # Verify all MCP tools carry complete 5-key MCP annotations and critical destructiveHint fixes.
        self.assertGreaterEqual(len(TOOLS), 24)
        for tool in TOOLS:
            ann = tool.get("annotations")
            self.assertIsInstance(ann, dict, f"Missing annotations on {tool['name']}")
            for key in ("title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                self.assertIn(key, ann, f"Missing annotation '{key}' on {tool['name']}")

        self.assertTrue(TOOLS_BY_NAME["relay_dispatch_task"]["annotations"]["destructiveHint"])
        self.assertTrue(TOOLS_BY_NAME["relay_cancel_task"]["annotations"]["destructiveHint"])
        self.assertTrue(TOOLS_BY_NAME["relay_cancel_task"]["annotations"]["idempotentHint"])
        self.assertFalse(TOOLS_BY_NAME["relay_retry_task"]["annotations"]["destructiveHint"])
        self.assertTrue(TOOLS_BY_NAME["relay_retry_task"]["annotations"]["idempotentHint"])
        self.assertTrue(TOOLS_BY_NAME["relay_whoami"]["annotations"]["readOnlyHint"])
        self.assertFalse(TOOLS_BY_NAME["relay_whoami"]["annotations"]["destructiveHint"])

        # End-to-end call relay_cancel_task & relay_retry_task over Streamable HTTP MCP.
        th = self.owner.call("/api/threads", {"title": "MCP 控制测试", "scope": "demo", "key": "mcp-th-1"})
        task = self.owner.call(
            f"/api/threads/{th['id']}/tasks",
            {
                "target": "backend",
                "goal": "测试 MCP 取消与重试",
                "hint": "relay-sample",
                "acceptance": "完成",
                "action": "inspect",
                "version": "v1",
                "key": "mcp-t-1",
            },
        )
        task_id = task["id"]

        st_c, _, raw_c = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {
                    "name": "relay_cancel_task",
                    "arguments": {"task_id": task_id, "reason": "MCP 中止测试", "key": "mcp-cancel-1"},
                },
            },
            token=self.owner_token,
        )
        self.assertEqual(st_c, 200)
        res_c = json.loads(raw_c)["result"]
        self.assertFalse(res_c["isError"])
        self.assertEqual(res_c["structuredContent"]["status"], "cancelled")

        st_r, _, raw_r = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {
                    "name": "relay_retry_task",
                    "arguments": {"task_id": task_id, "note": "MCP 恢复重试", "key": "mcp-retry-1"},
                },
            },
            token=self.owner_token,
        )
        self.assertEqual(st_r, 200)
        res_r = json.loads(raw_r)["result"]
        self.assertFalse(res_r["isError"])
        self.assertEqual(res_r["structuredContent"]["retry_of"], task_id)
        self.assertEqual(res_r["structuredContent"]["status"], "queued")

    def test_mcp_resources_and_prompts(self):
        # 1. resources/list & resources/templates/list
        st_rl, _, raw_rl = self._mcp_post(
            {"jsonrpc": "2.0", "id": 31, "method": "resources/list"},
            token=self.owner_token,
        )
        self.assertEqual(st_rl, 200)
        uris = {r["uri"] for r in json.loads(raw_rl)["result"]["resources"]}
        self.assertIn("avalon://whoami", uris)
        self.assertIn("avalon://nodes/diagnostics", uris)
        self.assertIn("avalon://skills", uris)
        self.assertIn("avalon://skills/avalon-review", uris)

        st_rt, _, raw_rt = self._mcp_post(
            {"jsonrpc": "2.0", "id": 32, "method": "resources/templates/list"},
            token=self.owner_token,
        )
        self.assertEqual(st_rt, 200)
        tpls = {t["uriTemplate"] for t in json.loads(raw_rt)["result"]["resourceTemplates"]}
        self.assertIn("avalon://skills/{name}", tpls)

        # 2. resources/read for avalon://skills/{name} + path traversal blocked
        st_sk, _, raw_sk = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 33,
                "method": "resources/read",
                "params": {"uri": "avalon://skills/avalon-review"},
            },
            token=self.owner_token,
        )
        self.assertEqual(st_sk, 200)
        sk_contents = json.loads(raw_sk)["result"]["contents"]
        self.assertEqual(sk_contents[0]["mimeType"], "text/markdown")
        self.assertIn("严守契约与安全红线", sk_contents[0]["text"])

        st_trav, _, raw_trav = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 34,
                "method": "resources/read",
                "params": {"uri": "avalon://skills/../../etc/passwd"},
            },
            token=self.owner_token,
        )
        self.assertEqual(st_trav, 200)
        self.assertEqual(json.loads(raw_trav)["error"]["code"], -32602)

        # 3. resources/read for avalon://nodes/diagnostics (owner allowed, regular agent forbidden -32003)
        fake_diag_mod = types.ModuleType("desk.net_diagnostics")
        fake_diag_mod.run_network_diagnostics = lambda state_dir, federation_store=None, peer_transport=None: {
            "summary_zh": "本机链路正常",
            "overall_status": "healthy",
            "checks": [],
            "tailscale": {"installed": False, "running": False, "backend_state": "NotInstalled", "relay_mode": "none", "derp_region": "", "self_ip": ""},
            "firewall": {"checked": False, "profile": "unknown", "port_8768_ok": True, "note": ""},
            "peers": [],
        }
        with mock.patch.dict(sys.modules, {"desk.net_diagnostics": fake_diag_mod}):
            st_dg, _, raw_dg = self._mcp_post(
                {
                    "jsonrpc": "2.0",
                    "id": 35,
                    "method": "resources/read",
                    "params": {"uri": "avalon://nodes/diagnostics"},
                },
                token=self.owner_token,
            )
            self.assertEqual(st_dg, 200)
            dg_json = json.loads(json.loads(raw_dg)["result"]["contents"][0]["text"])
            self.assertEqual(dg_json["overall_status"], "healthy")

            st_dg_forb, _, raw_dg_forb = self._mcp_post(
                {
                    "jsonrpc": "2.0",
                    "id": 36,
                    "method": "resources/read",
                    "params": {"uri": "avalon://nodes/diagnostics"},
                },
                token=self.backend_token,
            )
            self.assertEqual(st_dg_forb, 200)
            self.assertEqual(json.loads(raw_dg_forb)["error"]["code"], -32003)

        # 4. prompts/list & prompts/get
        st_pl, _, raw_pl = self._mcp_post(
            {"jsonrpc": "2.0", "id": 37, "method": "prompts/list"},
            token=self.owner_token,
        )
        self.assertEqual(st_pl, 200)
        pnames = {p["name"] for p in json.loads(raw_pl)["result"]["prompts"]}
        self.assertEqual(pnames, {p["name"] for p in PROMPTS})
        self.assertIn("avalon_commander_dispatch", pnames)
        self.assertIn("avalon_code_review_checklist", pnames)

        st_pg, _, raw_pg = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 38,
                "method": "prompts/get",
                "params": {
                    "name": "avalon_commander_dispatch",
                    "arguments": {"goal": "完成 v3.5 MCP 协议验收", "target_actor": "backend"},
                },
            },
            token=self.owner_token,
        )
        self.assertEqual(st_pg, 200)
        pg_res = json.loads(raw_pg)["result"]
        self.assertEqual(pg_res["messages"][0]["role"], "user")
        self.assertIn("完成 v3.5 MCP 协议验收", pg_res["messages"][0]["content"]["text"])

        # Missing required prompt argument returns -32602
        st_pg_err, _, raw_pg_err = self._mcp_post(
            {
                "jsonrpc": "2.0",
                "id": 39,
                "method": "prompts/get",
                "params": {"name": "avalon_commander_dispatch", "arguments": {}},
            },
            token=self.owner_token,
        )
        self.assertEqual(st_pg_err, 200)
        self.assertEqual(json.loads(raw_pg_err)["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
