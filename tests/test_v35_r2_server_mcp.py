"""Comprehensive regression tests for Avalon v3.5.0-rc2 Frontline 2 (r2-server-mcp).

Covers:
- desk/server.py decomposition into server_auth, server_routes_nodes, server_routes_tasks
  with full backward-compatible exports and 5 new frontend JS modules in STATIC
- NEW-P0-06 owner_only enforcement (blocking coordinator=True on sync/diagnostics/saber audit)
  plus merged_payload conflict resolution and Saber audit/memory query proxy with tokens/saber
- NEW-P1-08 global GET Host header validation (DNS Rebinding -> HTTP 421)
- Unified 32-token SAS_VISUAL_LEXICON & GET /api/nodes/pair/sas-lexicon verified against
  web/vendor/tabler-sprite.svg
- Store Local-First set_sync_hook, post-commit emission, idempotent echo-free
  apply_synced_thread / apply_synced_message, and Relay SyncEngine wiring + background loop
- Task retry can_initiate (NEW-P1-09), already_succeeded guard, and running task cancel
  triggering task.cancelled SSE + worker subprocess termination
- context_inspector ?thread_id= filtering and real avg_ttft_ms calculation
- handoff_mcp per-token_hash session quota isolation, OPTIONS Allow alignment,
  cancel_event handling, avalon://skills role isolation & traversal defense
- service.py --state handoff_mcp arg, Windows single-writer log rotation, and .svc-* cleanup
- enrollment.py cryptography fallback when openssl CLI is absent
- Zero bare os.replace() calls remaining in owned desk/ modules
"""
from __future__ import annotations

from contextlib import closing
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit
import uuid

from desk import (
    context_inspector,
    enrollment,
    handoff_mcp,
    server,
    server_auth,
    server_routes_nodes,
    server_routes_tasks,
    service,
    store as store_mod,
    worker as worker_mod,
)
from desk.admin import init
from desk.server import STATIC, Relay, build_sas_visual
from desk.server_routes_nodes import SAS_VISUAL_LEXICON, SAS_VISUAL_TONES
from desk.worker import Client, Heartbeat


REPO_ROOT = Path(__file__).resolve().parent.parent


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
        if "Host" in req_headers or "host" in req_headers:
            # Avoid http.client sending a duplicate default Host header.
            conn.putrequest(method, path, skip_host=True)
            for k, v in req_headers.items():
                conn.putheader(k, v)
            if raw_body is not None:
                conn.putheader("Content-Length", str(len(raw_body)))
            conn.endheaders(raw_body)
        else:
            conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data


def _api_json(
    port: int,
    method: str,
    path: str,
    token: str,
    body: dict | None = None,
    *,
    expected_status: int | tuple[int, ...] = (200, 201),
) -> dict:
    st, _, raw = _http_req(port, method, path, token=token, body=body)
    allowed = (expected_status,) if isinstance(expected_status, int) else expected_status
    if st not in allowed:
        raise AssertionError(f"{method} {path} expected {allowed}, got {st}: {raw.decode('utf-8', errors='replace')}")
    return json.loads(raw) if raw else {}


class _MockSaberHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        parsed = urlsplit(self.path)
        self.server.captured.append(
            {
                "method": "GET",
                "path": parsed.path,
                "query": parse_qs(parsed.query),
                "auth": self.headers.get("Authorization", ""),
            }
        )
        payload = {
            "ok": True,
            "path": parsed.path,
            "query": parse_qs(parsed.query),
            "items": [{"id": "mem-1", "tier": "semantic"}],
            "events": [{"id": "aud-1", "action": "memory.write"}],
        }
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class R2ServerMcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="avalon-r2-srv-")
        self.state = Path(self.tmp.name) / ".relay"
        init(self.state, seed_demo=True)
        self._register_extra_agents()
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.relay.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self.owner_token = (self.state / "tokens" / "owner").read_text(encoding="utf-8").strip()
        self.backend_token = (self.state / "tokens" / "backend").read_text(encoding="utf-8").strip()
        self.coord_token = (self.state / "tokens" / "leadcoord").read_text(encoding="utf-8").strip()
        self.noinit_token = (self.state / "tokens" / "observer").read_text(encoding="utf-8").strip()
        self.owner = Client(self.url, self.owner_token)
        self.backend = Client(self.url, self.backend_token)
        self.observer = Client(self.url, self.noinit_token)

    def _register_extra_agents(self):
        id_path = self.state / "identities.json"
        identities = json.loads(id_path.read_text(encoding="utf-8"))
        coord_tok = secrets.token_urlsafe(32)
        obs_tok = secrets.token_urlsafe(32)
        identities["leadcoord"] = {
            "name": "Lead Coordinator",
            "location": "test",
            "role": "agent",
            "scopes": ["demo"],
            "coordinator": True,
            "can_initiate": True,
            "token_hash": hashlib.sha256(coord_tok.encode("utf-8")).hexdigest(),
        }
        identities["observer"] = {
            "name": "Observer Agent",
            "location": "test",
            "role": "agent",
            "scopes": ["demo"],
            "coordinator": False,
            "can_initiate": False,
            "token_hash": hashlib.sha256(obs_tok.encode("utf-8")).hexdigest(),
        }
        id_path.write_text(json.dumps(identities, ensure_ascii=False, indent=2), encoding="utf-8")
        (self.state / "tokens" / "leadcoord").write_text(coord_tok + "\n", encoding="utf-8")
        (self.state / "tokens" / "observer").write_text(obs_tok + "\n", encoding="utf-8")

    def tearDown(self):
        self.relay.shutdown()
        self.relay.server_close()
        self.tmp.cleanup()

    def test_server_decomposition_and_static_allowlist(self):
        # 1. desk/server.py must have shed >= 1,000 lines from the 3,739-line monolith.
        server_lines = (REPO_ROOT / "desk" / "server.py").read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(
            len(server_lines),
            2700,
            f"Expected desk/server.py <= 2700 lines after decomposition, got {len(server_lines)}",
        )

        # 2. Submodules exist and desk.server retains backward-compatible re-exports.
        for attr in (
            "Relay",
            "Handler",
            "STATIC",
            "BRAND_ASSETS",
            "build_sas_visual",
            "check_write_origin",
            "is_valid_host_header",
            "_load_saber_internal_token",
            "read_governance_policy",
            "write_governance_policy",
        ):
            self.assertTrue(hasattr(server, attr), f"Missing backward-compat export desk.server.{attr}")
        self.assertIs(server.check_write_origin, server_auth.check_write_origin)
        self.assertIs(server.build_sas_visual, server_routes_nodes.build_sas_visual)
        self.assertIs(server.read_governance_policy, server_routes_tasks.read_governance_policy)

        # 3. Five new frontend JS modules + existing v35 static files registered in STATIC.
        expected_new_js = (
            "/pairing-dialog.js",
            "/command-palette.js",
            "/desktop-prefs-ui.js",
            "/star-ring-canvas.js",
            "/sanctuary-commander.js",
        )
        for route in expected_new_js:
            self.assertEqual(STATIC.get(route), route.lstrip("/"))
        for legacy in ("/v35-ui.css", "/v35-mascot.css", "/qr-svg.js"):
            self.assertIn(legacy, STATIC)

        with tempfile.TemporaryDirectory(prefix="avalon-r2-web-") as tmp_web:
            web_dir = Path(tmp_web)
            for route in expected_new_js:
                (web_dir / route.lstrip("/")).write_text("export const ok = true;\n", encoding="utf-8")
            with mock.patch("desk.server.WEB", web_dir):
                for route in expected_new_js:
                    st, hdrs, raw = _http_req(self.port, "GET", route)
                    self.assertEqual(st, 200, f"Failed serving {route}")
                    self.assertEqual(hdrs.get("content-type"), "application/javascript; charset=utf-8")
                    self.assertIn(b"export const ok", raw)

    def test_owner_only_enforcement_for_coordinator_and_saber_proxy(self):
        # Verify leadcoord really is authenticated as a coordinator agent (not owner).
        st_me, _, raw_me = _http_req(self.port, "GET", "/api/me", token=self.coord_token)
        self.assertEqual(st_me, 200)
        me_data = json.loads(raw_me)
        self.assertEqual(me_data.get("id") or me_data.get("actor"), "leadcoord")
        self.assertFalse(me_data.get("is_owner"))

        # Stub SyncEngine & NetDiagnostics so owner calls return 200 while coordinator is blocked 403.
        resolved_calls: list[dict] = []

        class FakeSyncEngine:
            def get_status(self):
                return {"enabled": True, "local_node_id": "node-test", "local_hlc": "1:0:node-test"}

            def trigger_sync(self, peer_node_id=None):
                return {"ok": True, "peer_node_id": peer_node_id}

            def list_conflicts(self, status=None, limit=50):
                return [{"id": "conf-1", "status": status or "open"}]

            def resolve_conflict(self, conflict_id, resolution, *, resolved_by=None, merged_payload=None):
                resolved_calls.append(
                    {
                        "conflict_id": conflict_id,
                        "resolution": resolution,
                        "resolved_by": resolved_by,
                        "merged_payload": merged_payload,
                    }
                )
                return {"id": conflict_id, "resolution": resolution, "merged_payload": merged_payload}

            def list_room_acls(self):
                return [{"room_id": "room-1", "allowed_nodes": ["node-a"]}]

            def set_room_acl(self, room_id, allowed_nodes=None, **kwargs):
                return {"room_id": room_id, "allowed_nodes": list(allowed_nodes or [])}

        fake_diag_mod = types.ModuleType("desk.net_diagnostics")
        fake_diag_mod.run_network_diagnostics = lambda state_dir=None, **kw: {"overall": "healthy", "checks": []}
        self.relay.sync_engine = FakeSyncEngine()

        # Spin up mock Saber HTTP server and write dedicated tokens/saber (distinct from tokens/owner).
        saber_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockSaberHandler)
        saber_srv.captured = []
        saber_thread = threading.Thread(target=saber_srv.serve_forever, daemon=True)
        saber_thread.start()
        saber_port = saber_srv.server_port
        saber_secret = "saber-dedicated-token-987654321"
        (self.state / "tokens" / "saber").write_text(saber_secret + "\n", encoding="utf-8")

        try:
            with (
                mock.patch.dict(sys.modules, {"desk.net_diagnostics": fake_diag_mod}),
                mock.patch.dict("os.environ", {"AVALON_SABER_PORT": str(saber_port)}),
            ):
                # NEW-P0-06: coordinator=True MUST be rejected with 403 on all privileged endpoints.
                for method, route, body in (
                    ("GET", "/api/nodes/sync/status", None),
                    ("POST", "/api/nodes/sync/trigger", {}),
                    ("GET", "/api/nodes/sync/conflicts", None),
                    ("POST", "/api/nodes/sync/conflicts/conf-1/resolve", {"resolution": "keep_local"}),
                    ("GET", "/api/nodes/sync/acl", None),
                    ("POST", "/api/nodes/sync/acl", {"room_id": "room-1", "allowed_nodes": ["node-a"]}),
                    ("GET", "/api/nodes/diagnostics", None),
                    ("GET", "/api/saber/audit", None),
                ):
                    st, _, _ = _http_req(self.port, method, route, token=self.coord_token, body=body)
                    self.assertEqual(st, 403, f"Coordinator must get 403 on {method} {route}, got {st}")

                # Owner succeeds and merged_payload is forwarded cleanly on conflict resolution.
                st_res, _, raw_res = _http_req(
                    self.port,
                    "POST",
                    "/api/nodes/sync/conflicts/conf-1/resolve",
                    token=self.owner_token,
                    body={"resolution": "manual_merge", "merged_payload": {"body": "combined text"}},
                )
                self.assertEqual(st_res, 200)
                self.assertEqual(len(resolved_calls), 1)
                self.assertEqual(resolved_calls[0]["merged_payload"], {"body": "combined text"})

                # Owner GET /api/nodes/diagnostics returns 200.
                st_diag, _, raw_diag = _http_req(self.port, "GET", "/api/nodes/diagnostics", token=self.owner_token)
                self.assertEqual(st_diag, 200)
                self.assertEqual(json.loads(raw_diag)["overall"], "healthy")

                # Owner GET /api/saber/audit proxies to :saber_port/audit using tokens/saber
                # and forwards tool_name, caller_tier, and legacy tool -> tool_name alias.
                st_aud, _, raw_aud = _http_req(
                    self.port,
                    "GET",
                    "/api/saber/audit?limit=15&action=write&tool_name=remember_fact&caller_tier=external_peer",
                    token=self.owner_token,
                )
                self.assertEqual(st_aud, 200)
                aud_body = json.loads(raw_aud)
                self.assertEqual(aud_body["path"], "/audit")
                self.assertEqual(aud_body["query"].get("limit"), ["15"])
                self.assertEqual(aud_body["query"].get("tool_name"), ["remember_fact"])
                self.assertEqual(aud_body["query"].get("caller_tier"), ["external_peer"])

                st_aud_alias, _, raw_aud_alias = _http_req(
                    self.port,
                    "GET",
                    "/api/saber/audit?tool=convene_roundtable&decision=deny",
                    token=self.owner_token,
                )
                self.assertEqual(st_aud_alias, 200)
                aud_alias_body = json.loads(raw_aud_alias)
                self.assertEqual(aud_alias_body["query"].get("tool_name"), ["convene_roundtable"])
                self.assertEqual(aud_alias_body["query"].get("decision"), ["deny"])

                # Owner GET /api/saber/memory forwards tier & include_superseded query parameters.
                st_mem, _, raw_mem = _http_req(
                    self.port,
                    "GET",
                    "/api/saber/memory?tier=semantic&include_superseded=1&limit=10",
                    token=self.owner_token,
                )
                self.assertEqual(st_mem, 200)
                mem_body = json.loads(raw_mem)
                self.assertEqual(mem_body["path"], "/memory")
                self.assertEqual(mem_body["query"].get("tier"), ["semantic"])
                self.assertEqual(mem_body["query"].get("include_superseded"), ["1"])

                # Confirm tokens/saber (NOT tokens/owner) was sent to Saber internal API.
                self.assertGreaterEqual(len(saber_srv.captured), 2)
                for req in saber_srv.captured:
                    self.assertEqual(req["auth"], f"Bearer {saber_secret}")
                    self.assertNotEqual(req["auth"], f"Bearer {self.owner_token}")
        finally:
            saber_srv.shutdown()
            saber_srv.server_close()

    def test_global_get_host_dns_rebinding_guard(self):
        # Malicious or malformed Host headers must be rejected with HTTP 421 across all GET routes.
        bad_hosts = (
            "evil.example:8765",
            "evil.example",
            "127.0.0.1@evil.example",
            "127.0.0.1:99999",
            "localhost.evil.example:8765",
        )
        for bad_host in bad_hosts:
            for route in ("/healthz", "/api/me", "/style.css"):
                st, _, _ = _http_req(
                    self.port,
                    "GET",
                    route,
                    token=self.owner_token if route == "/api/me" else None,
                    headers={"Host": bad_host},
                )
                self.assertEqual(st, 421, f"Expected 421 for GET {route} with Host={bad_host!r}, got {st}")

        # Valid loopback Host headers continue working normally.
        for good_host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            st_h, _, _ = _http_req(self.port, "GET", "/healthz", headers={"Host": good_host})
            self.assertEqual(st_h, 200, f"Expected 200 for /healthz with Host={good_host!r}")
            st_me, _, _ = _http_req(
                self.port, "GET", "/api/me", token=self.owner_token, headers={"Host": good_host}
            )
            self.assertEqual(st_me, 200, f"Expected 200 for /api/me with Host={good_host!r}")

    def test_sas_32_lexicon_icons_exist_in_tabler_sprite(self):
        sprite_path = REPO_ROOT / "web" / "vendor" / "tabler-sprite.svg"
        self.assertTrue(sprite_path.is_file(), f"Missing sprite file: {sprite_path}")
        sprite_svg = sprite_path.read_text(encoding="utf-8")
        symbol_ids = set(re.findall(r'<symbol\s+id="([^"]+)"', sprite_svg))
        self.assertGreater(len(symbol_ids), 32)

        self.assertEqual(len(SAS_VISUAL_LEXICON), 32)
        seen_ids: set[str] = set()
        seen_icons: set[str] = set()
        allowed_tones = set(SAS_VISUAL_TONES)
        self.assertEqual(allowed_tones, {"gold", "cyan", "violet", "emerald"})

        for token_id, icon, label, tone in SAS_VISUAL_LEXICON:
            self.assertNotIn(token_id, seen_ids)
            self.assertNotIn(icon, seen_icons)
            seen_ids.add(token_id)
            seen_icons.add(icon)
            self.assertIn(
                icon,
                symbol_ids,
                f"SAS icon {icon!r} not found in web/vendor/tabler-sprite.svg",
            )
            self.assertTrue(isinstance(label, str) and label.strip())
            self.assertIn(tone, allowed_tones)

        # GET /api/nodes/pair/sas-lexicon exports identical 32-item table.
        st, _, raw = _http_req(self.port, "GET", "/api/nodes/pair/sas-lexicon", token=self.owner_token)
        self.assertEqual(st, 200)
        payload = json.loads(raw)
        self.assertEqual(payload["count"], 32)
        self.assertEqual(len(payload["lexicon"]), 32)
        self.assertEqual([x["icon"] for x in payload["lexicon"]], [item[1] for item in SAS_VISUAL_LEXICON])

        # build_sas_visual emits icon/label/tone drawn from the same lexicon.
        vis_bundle = build_sas_visual("abcdef1234567890")
        vis = vis_bundle["badges"]
        self.assertEqual(len(vis), 4)
        for item in vis:
            self.assertIn(item["icon"], seen_icons)
            self.assertIn(item["tone"], allowed_tones)
            self.assertTrue(item["label"])

    def test_store_sync_hook_and_echo_free_idempotent_replay(self):
        recorded_ops: list[dict] = []
        self.relay.store.set_sync_hook(lambda op: recorded_ops.append(dict(op)))

        # 1. Local thread creation & message post emit post-commit sync ops.
        tid = _api_json(
            self.port,
            "POST",
            "/api/threads",
            self.owner_token,
            {"key": f"sync-{uuid.uuid4().hex[:8]}", "title": "Sync Hook Thread", "scope": "demo"},
        )["id"]
        msg = _api_json(
            self.port,
            "POST",
            f"/api/threads/{tid}/messages",
            self.owner_token,
            {"key": f"m1-{uuid.uuid4().hex[:8]}", "text": "hello local-first"},
        )
        self.assertEqual([op["entity_type"] for op in recorded_ops], ["thread", "message"])
        self.assertEqual(recorded_ops[0]["entity_id"], tid)
        self.assertEqual(recorded_ops[1]["entity_id"], msg["id"])

        # 2. Failed write must NOT fire sync hook.
        count_before_err = len(recorded_ops)
        st_bad, _, _ = _http_req(
            self.port,
            "POST",
            "/api/threads/nonexistent-thread-id/messages",
            token=self.owner_token,
            body={"key": f"mbad-{uuid.uuid4().hex[:8]}", "text": "should fail"},
        )
        self.assertEqual(st_bad, 404)
        self.assertEqual(len(recorded_ops), count_before_err)

        # 3. Hook raising exception must NEVER break SQLite write transaction.
        def _broken_hook(_op):
            raise RuntimeError("simulated sync log failure")

        self.relay.store.set_sync_hook(_broken_hook)
        msg2 = _api_json(
            self.port,
            "POST",
            f"/api/threads/{tid}/messages",
            self.owner_token,
            {"key": f"m2-{uuid.uuid4().hex[:8]}", "text": "still persisted despite hook error"},
        )
        self.assertTrue(msg2.get("id"))
        self.relay.store.set_sync_hook(lambda op: recorded_ops.append(dict(op)))

        # 4. Idempotent echo-free replay: apply_synced_thread & apply_synced_message.
        ops_before_replay = len(recorded_ops)
        remote_tid = str(uuid.uuid4())
        remote_mid = str(uuid.uuid4())
        out_of_order_tid = str(uuid.uuid4())
        out_of_order_mid = str(uuid.uuid4())

        r1 = self.relay.store.apply_synced_thread(
            {"id": remote_tid, "title": "Remote Thread", "actor": "owner"},
            origin_node_id="node-remote-alpha",
        )
        self.assertTrue(r1["applied"])
        self.assertFalse(r1["duplicate"])
        self.assertEqual(r1["origin_node_id"], "node-remote-alpha")

        # Duplicate thread replay is a clean no-op.
        r1_dup = self.relay.store.apply_synced_thread(
            {"id": remote_tid, "title": "Remote Thread", "actor": "owner"},
            origin_node_id="node-remote-alpha",
        )
        self.assertFalse(r1_dup["applied"])
        self.assertTrue(r1_dup["duplicate"])

        r2 = self.relay.store.apply_synced_message(
            {
                "id": remote_mid,
                "thread_id": remote_tid,
                "actor": "owner",
                "text": "synced payload",
                "kind": "chat",
            },
            origin_node_id="node-remote-alpha",
        )
        self.assertTrue(r2["applied"])
        self.assertFalse(r2["duplicate"])

        r2_dup = self.relay.store.apply_synced_message(
            {
                "id": remote_mid,
                "thread_id": remote_tid,
                "actor": "owner",
                "text": "synced payload",
            },
            origin_node_id="node-remote-alpha",
        )
        self.assertFalse(r2_dup["applied"])
        self.assertTrue(r2_dup["duplicate"])

        # Out-of-order message arriving before its thread creates placeholder thread & persists cleanly.
        r3 = self.relay.store.apply_synced_message(
            {
                "id": out_of_order_mid,
                "thread_id": out_of_order_tid,
                "actor": "owner",
                "text": "arrived before thread",
            },
            origin_node_id="node-remote-beta",
        )
        self.assertTrue(r3["applied"])

        # Replay MUST NOT echo back into sync_hook!
        self.assertEqual(len(recorded_ops), ops_before_replay, "Synced replay must never echo into sync_hook")

        # Verify synced rows & origin_node_id persisted directly in central.sqlite.
        with closing(sqlite3.connect(str(self.state / "central.sqlite"))) as conn:
            t_row = conn.execute("SELECT title FROM threads WHERE id = ?", (remote_tid,)).fetchone()
            m_row = conn.execute("SELECT text, details FROM messages WHERE id = ?", (remote_mid,)).fetchone()
            p_row = conn.execute("SELECT id FROM threads WHERE id = ?", (out_of_order_tid,)).fetchone()
            pm_row = conn.execute("SELECT details FROM messages WHERE id = ?", (out_of_order_mid,)).fetchone()
        self.assertEqual(t_row[0], "Remote Thread")
        self.assertEqual(m_row[0], "synced payload")
        m_details = json.loads(m_row[1])
        self.assertEqual(m_details["origin_node_id"], "node-remote-alpha")
        self.assertTrue(m_details["from_sync"])
        self.assertIsNotNone(p_row)
        self.assertEqual(json.loads(pm_row[0])["origin_node_id"], "node-remote-beta")

    def test_relay_sync_engine_wiring_real_node_id_and_background_loop(self):
        init_calls: list[dict] = []
        loop_events: list[str] = []

        class StubSyncEngine:
            def __init__(self, state_dir, local_node_id="", *, event_bus=None, store=None):
                init_calls.append(
                    {
                        "state_dir": Path(state_dir),
                        "local_node_id": local_node_id,
                        "event_bus": event_bus,
                        "store": store,
                    }
                )

            def start_background_loop(self):
                loop_events.append("start")

            def stop_background_loop(self):
                loop_events.append("stop")

        fake_mod = types.ModuleType("desk.sync_engine")
        fake_mod.SyncEngine = StubSyncEngine

        with mock.patch.dict(sys.modules, {"desk.sync_engine": fake_mod}):
            self.relay.sync_engine = None
            eng = self.relay.get_sync_engine()
            self.assertIsInstance(eng, StubSyncEngine)
            self.assertEqual(len(init_calls), 1)
            local_nid = init_calls[0]["local_node_id"]
            self.assertTrue(local_nid)
            self.assertNotEqual(local_nid, "node-.relay")
            self.assertIs(init_calls[0]["event_bus"], self.relay.event_bus)
            self.assertIs(init_calls[0]["store"], self.relay.store)

            # Peer runtime lifecycle starts & stops sync engine background loop cleanly.
            self.relay._start_peer_runtime()
            self.relay._stop_peer_runtime()
            self.assertIn("start", loop_events)
            self.assertIn("stop", loop_events)

    def test_retry_can_initiate_and_running_task_cancel_aborts_worker(self):
        # 1. NEW-P1-09: agent with can_initiate=False cannot retry even its own failed task.
        tid = _api_json(
            self.port,
            "POST",
            "/api/threads",
            self.owner_token,
            {"key": f"retry-auth-{uuid.uuid4().hex[:8]}", "title": "Retry Auth Thread", "scope": "demo"},
        )["id"]
        task = _api_json(
            self.port,
            "POST",
            f"/api/threads/{tid}/tasks",
            self.owner_token,
            {
                "target": "observer",
                "goal": "执行只读检查",
                "hint": "relay-sample",
                "context": "验证重试权限",
                "acceptance": "返回结果",
                "action": "inspect",
                "version": "v1",
                "key": f"t-obs-{uuid.uuid4().hex[:8]}",
            },
        )
        leased = _api_json(self.port, "POST", "/api/claim", self.noinit_token, {})["task"]
        self.assertEqual(leased["id"], task["id"])
        _api_json(
            self.port,
            "POST",
            f"/api/tasks/{task['id']}/events",
            self.noinit_token,
            {"lease": leased["lease"], "status": "failed", "text": "boom", "key": f"ev-f-{uuid.uuid4().hex[:8]}"},
        )

        st_forbid, _, _ = _http_req(
            self.port,
            "POST",
            f"/api/tasks/{task['id']}/retry",
            token=self.noinit_token,
            body={},
        )
        self.assertEqual(st_forbid, 403, "Agent with can_initiate=False must not be allowed to retry")

        # Also verify the exact NEW-P1-09 path: original task initiator (actor == task["actor"])
        # whose can_initiate was later revoked MUST still be blocked with 403 on retry.
        expert_tok = (self.state / "tokens" / "expert").read_text(encoding="utf-8").strip()
        task_by_expert = _api_json(
            self.port,
            "POST",
            f"/api/threads/{tid}/tasks",
            self.owner_token,
            {
                "target": "observer",
                "goal": "验证收回派单权后不能重试",
                "hint": "relay-sample",
                "context": "NEW-P1-09",
                "acceptance": "403",
                "action": "inspect",
                "version": "v1",
                "key": f"t-expert-{uuid.uuid4().hex[:8]}",
            },
        )
        leased_e = _api_json(self.port, "POST", "/api/claim", self.noinit_token, {})["task"]
        self.assertEqual(leased_e["id"], task_by_expert["id"])
        _api_json(
            self.port,
            "POST",
            f"/api/tasks/{task_by_expert['id']}/events",
            self.noinit_token,
            {"lease": leased_e["lease"], "status": "failed", "text": "fail", "key": f"ev-ef-{uuid.uuid4().hex[:8]}"},
        )
        with closing(sqlite3.connect(str(self.state / "central.sqlite"))) as conn, conn:
            conn.execute("UPDATE tasks SET actor='expert' WHERE id=?", (task_by_expert["id"],))
        self.relay.store.identities["expert"]["can_initiate"] = False
        try:
            st_revoked, _, _ = _http_req(
                self.port,
                "POST",
                f"/api/tasks/{task_by_expert['id']}/retry",
                token=expert_tok,
                body={},
            )
            self.assertEqual(st_revoked, 403, "Initiator with revoked can_initiate must get 403 on retry")
        finally:
            self.relay.store.identities["expert"]["can_initiate"] = True

        # Owner retries -> new task succeeds -> retrying original failed task again returns
        # idempotent already_retried + already_succeeded without spawning a duplicate task.
        st_retry, _, raw_retry = _http_req(
            self.port,
            "POST",
            f"/api/tasks/{task['id']}/retry",
            token=self.owner_token,
            body={},
        )
        self.assertEqual(st_retry, 200)
        retried_task = json.loads(raw_retry)["task"]
        leased2 = _api_json(self.port, "POST", "/api/claim", self.noinit_token, {})["task"]
        self.assertEqual(leased2["id"], retried_task["id"])
        _api_json(
            self.port,
            "POST",
            f"/api/tasks/{retried_task['id']}/events",
            self.noinit_token,
            {"lease": leased2["lease"], "status": "running", "text": "run", "key": f"ev-r-{uuid.uuid4().hex[:8]}"},
        )
        _api_json(
            self.port,
            "POST",
            f"/api/tasks/{retried_task['id']}/events",
            self.noinit_token,
            {"lease": leased2["lease"], "status": "succeeded", "text": "ok", "key": f"ev-s-{uuid.uuid4().hex[:8]}"},
        )

        st_dup, _, raw_dup = _http_req(
            self.port,
            "POST",
            f"/api/tasks/{task['id']}/retry",
            token=self.owner_token,
            body={},
        )
        self.assertEqual(st_dup, 200)
        dup_data = json.loads(raw_dup)
        self.assertTrue(dup_data.get("already_retried"))
        self.assertTrue(dup_data.get("already_succeeded"))
        self.assertEqual(dup_data["task"]["id"], retried_task["id"])

        # 2. Cancelling a running task emits task.cancelled SSE, rejects /renew with 409,
        #    and causes Heartbeat to immediately terminate the running subprocess.
        run_task = _api_json(
            self.port,
            "POST",
            f"/api/threads/{tid}/tasks",
            self.owner_token,
            {
                "target": "backend",
                "goal": "长时间运行任务",
                "hint": "relay-sample",
                "context": "测试取消中止子进程",
                "acceptance": "收到取消立即终止",
                "action": "inspect",
                "version": "v1",
                "key": f"t-run-{uuid.uuid4().hex[:8]}",
            },
        )
        leased_run = _api_json(self.port, "POST", "/api/claim", self.backend_token, {})["task"]
        self.assertEqual(leased_run["id"], run_task["id"])
        _api_json(
            self.port,
            "POST",
            f"/api/tasks/{run_task['id']}/events",
            self.backend_token,
            {"lease": leased_run["lease"], "status": "running", "text": "running", "key": f"ev-run-{uuid.uuid4().hex[:8]}"},
        )

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            with (
                self.relay.event_bus.subscribe(event_types=["task.cancelled"], actor="backend", is_owner=False) as sub,
                Heartbeat(self.backend, leased_run, watch_cancel=True) as hb,
            ):
                hb.register_process(proc)
                # Give the SSE cancel watcher a short moment to connect before cancelling.
                time.sleep(0.15)
                st_cancel, _, _ = _http_req(
                    self.port,
                    "POST",
                    f"/api/tasks/{run_task['id']}/cancel",
                    token=self.owner_token,
                    body={"reason": "owner_abort"},
                )
                self.assertEqual(st_cancel, 200)

                # Event bus received task.cancelled.
                ev = sub.get(timeout=3.0)
                self.assertIsNotNone(ev)
                self.assertEqual(ev.get("event") or ev.get("type") or ev.get("topic"), "task.cancelled")
                ev_data = ev.get("data") or ev.get("payload") or {}
                self.assertEqual(ev_data.get("task_id"), run_task["id"])

                # Heartbeat SSE watcher aborts the registered subprocess promptly.
                self.assertIsNotNone(proc.wait(timeout=5.0))
                self.assertTrue(hb.cancelled.is_set())

                # Subsequent /renew on cancelled running task returns 409.
                st_renew, _, _ = _http_req(
                    self.port,
                    "POST",
                    f"/api/tasks/{run_task['id']}/renew",
                    token=self.backend_token,
                    body={"lease": leased_run["lease"]},
                )
                self.assertEqual(st_renew, 409)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)

    def test_context_inspector_thread_filter_and_avg_ttft_ms(self):
        t1 = _api_json(
            self.port,
            "POST",
            "/api/threads",
            self.owner_token,
            {"key": f"ctx-a-{uuid.uuid4().hex[:8]}", "title": "Alpha Thread", "scope": "demo"},
        )["id"]
        t2 = _api_json(
            self.port,
            "POST",
            "/api/threads",
            self.owner_token,
            {"key": f"ctx-b-{uuid.uuid4().hex[:8]}", "title": "Beta Thread", "scope": "demo"},
        )["id"]
        _api_json(
            self.port,
            "POST",
            f"/api/threads/{t1}/messages",
            self.owner_token,
            {"key": f"ctxm1-{uuid.uuid4().hex[:8]}", "text": "short alpha message"},
        )
        _api_json(
            self.port,
            "POST",
            f"/api/threads/{t2}/messages",
            self.owner_token,
            {"key": f"ctxm2-{uuid.uuid4().hex[:8]}", "text": "very long beta message " * 120},
        )

        # Without gateway-usage.sqlite, avg_ttft_ms must be None (JSON null).
        st1, _, raw1 = _http_req(
            self.port, "GET", f"/api/context-anatomy?thread_id={t1}", token=self.owner_token
        )
        self.assertEqual(st1, 200)
        d1 = json.loads(raw1)
        self.assertEqual(d1["scope"], "thread")
        self.assertEqual(d1["thread_id"], t1)
        self.assertIsNone(d1["gateway_recent"]["avg_ttft_ms"])

        st2, _, raw2 = _http_req(
            self.port, "GET", f"/api/context-anatomy?thread_id={t2}", token=self.owner_token
        )
        self.assertEqual(st2, 200)
        d2 = json.loads(raw2)
        self.assertEqual(d2["scope"], "thread")
        self.assertEqual(d2["thread_id"], t2)
        self.assertGreater(d2["total_tokens"], d1["total_tokens"])

        # Seed gateway-usage.sqlite with ttft_ms rows and verify real average.
        usage_db = self.state / "gateway-usage.sqlite"
        with closing(sqlite3.connect(str(usage_db))) as conn:
            conn.execute(
                """
                CREATE TABLE requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT,
                    alias TEXT,
                    model TEXT,
                    agent TEXT,
                    status INTEGER,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    cached_tokens INTEGER,
                    ttft_ms REAL
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO requests
                (timestamp, alias, model, agent, status, prompt_tokens, completion_tokens, cached_tokens, ttft_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("2026-01-01T00:00:01Z", "fast", "m1", "owner", 200, 1000, 100, 500, 120.0),
                    ("2026-01-01T00:00:02Z", "fast", "m1", "owner", 200, 1000, 100, 500, 240.0),
                    ("2026-01-01T00:00:03Z", "fast", "m1", "owner", 200, 1000, 100, 500, 0.0),
                    ("2026-01-01T00:00:04Z", "fast", "m1", "owner", 200, 1000, 100, 500, None),
                ],
            )
            conn.commit()

        st3, _, raw3 = _http_req(self.port, "GET", "/api/context-anatomy", token=self.owner_token)
        self.assertEqual(st3, 200)
        d3 = json.loads(raw3)
        self.assertEqual(d3["gateway_recent"]["avg_ttft_ms"], 180.0)

    def test_mcp_session_quota_isolation_cancel_and_skills_acl(self):
        # 1. Per-token_hash_prefix quota prevents low-priv actor from evicting owner's session.
        reg = handoff_mcp.MCPSessionRegistry()
        owner_sess = reg.create(actor="owner", token_hash="owner_hash_aaaaaaaa", protocol_version="2025-11-25")
        low_ids = [
            reg.create(actor="backend", token_hash="backend_hash_bbbbbb", protocol_version="2025-11-25")["session_id"]
            for _ in range(handoff_mcp.MCP_MAX_SESSIONS_PER_TOKEN + 8)
        ]
        # Owner's session must still be alive!
        got_owner, err_owner = reg.get(owner_sess["session_id"], actor="owner", token_hash="owner_hash_aaaaaaaa")
        self.assertIsNotNone(got_owner)
        self.assertEqual(err_owner, "ok")
        # Earliest low-priv session was evicted to stay within per-token cap.
        got_old, err_old = reg.get(low_ids[0], actor="backend", token_hash="backend_hash_bbbbbb")
        self.assertIsNone(got_old)
        self.assertEqual(err_old, "not_found")
        # Same actor presenting a different token_hash is rejected with forbidden.
        got_mismatch, err_mismatch = reg.get(
            owner_sess["session_id"], actor="owner", token_hash="rotated_other_hash_123"
        )
        self.assertIsNone(got_mismatch)
        self.assertEqual(err_mismatch, "forbidden")

        # 2. Live MCP HTTP server: OPTIONS Allow matches GET 405, cancel_event blocks call,
        #    and avalon://skills isolates private workspace skills to owner/coordinator.
        skill_dir = self.state / "saber-skills" / "secret-ops"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# Secret Ops\n\nOwner private playbook.\n", encoding="utf-8")

        mcp_srv = handoff_mcp.create_http_server(
            self.url,
            host="127.0.0.1",
            port=0,
            state_dir=self.state,
        )
        mcp_thread = threading.Thread(target=mcp_srv.serve_forever, daemon=True)
        mcp_thread.start()
        mcp_port = mcp_srv.server_port
        try:
            # OPTIONS Allow aligns with GET 405 (POST, DELETE, OPTIONS).
            st_opt, hdr_opt, _ = _http_req(mcp_port, "OPTIONS", "/mcp")
            self.assertEqual(st_opt, 204)
            self.assertEqual(hdr_opt.get("allow"), "POST, DELETE, OPTIONS")
            st_get, hdr_get, _ = _http_req(mcp_port, "GET", "/mcp", token=self.owner_token)
            self.assertEqual(st_get, 405)
            self.assertEqual(hdr_get.get("allow"), "POST, DELETE, OPTIONS")

            # Helper to initialize an MCP session over HTTP.
            def _init_session(tok: str) -> str:
                st, hdrs, _ = _http_req(
                    mcp_port,
                    "POST",
                    "/mcp",
                    token=tok,
                    body={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": handoff_mcp.DEFAULT_PROTOCOL_VERSION,
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1.0"},
                        },
                    },
                )
                self.assertEqual(st, 200)
                sid = hdrs.get("mcp-session-id")
                self.assertTrue(sid)
                return sid

            owner_sid = _init_session(self.owner_token)
            backend_sid = _init_session(self.backend_token)

            # Owner can list & read custom workspace skill.
            st_o_list, _, raw_o_list = _http_req(
                mcp_port,
                "POST",
                "/mcp",
                token=self.owner_token,
                headers={"Mcp-Session-Id": owner_sid},
                body={"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "avalon://skills"}},
            )
            self.assertEqual(st_o_list, 200)
            o_list_text = json.loads(raw_o_list)["result"]["contents"][0]["text"]
            self.assertIn("secret-ops", o_list_text)

            st_o_read, _, raw_o_read = _http_req(
                mcp_port,
                "POST",
                "/mcp",
                token=self.owner_token,
                headers={"Mcp-Session-Id": owner_sid},
                body={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "resources/read",
                    "params": {"uri": "avalon://skills/secret-ops"},
                },
            )
            self.assertEqual(st_o_read, 200)
            self.assertIn("Owner private playbook", json.loads(raw_o_read)["result"]["contents"][0]["text"])

            # Non-owner backend agent MUST NOT read private skill (-32003) and cannot traverse via %2e%2e (-32602).
            st_b_read, _, raw_b_read = _http_req(
                mcp_port,
                "POST",
                "/mcp",
                token=self.backend_token,
                headers={"Mcp-Session-Id": backend_sid},
                body={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "resources/read",
                    "params": {"uri": "avalon://skills/secret-ops"},
                },
            )
            self.assertEqual(st_b_read, 200)
            self.assertEqual(json.loads(raw_b_read)["error"]["code"], -32003)

            st_trav, _, raw_trav = _http_req(
                mcp_port,
                "POST",
                "/mcp",
                token=self.owner_token,
                headers={"Mcp-Session-Id": owner_sid},
                body={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "resources/read",
                    "params": {"uri": "avalon://skills/%2e%2e/tokens/owner"},
                },
            )
            self.assertEqual(st_trav, 200)
            self.assertEqual(json.loads(raw_trav)["error"]["code"], -32602)

            # cancel_event set on session terminates it immediately (HTTP 404 on next call,
            # and DELETE /mcp signals cancel_event for any in-flight call).
            sess_obj = mcp_srv.sessions._sessions[owner_sid]
            sess_obj["cancel_event"].set()
            st_canc, _, _ = _http_req(
                mcp_port,
                "POST",
                "/mcp",
                token=self.owner_token,
                headers={"Mcp-Session-Id": owner_sid},
                body={"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "avalon://skills"}},
            )
            self.assertEqual(st_canc, 404)

            # DELETE /mcp sets cancel_event on the active session record.
            b_rec = mcp_srv.sessions._sessions[backend_sid]
            self.assertFalse(b_rec["cancel_event"].is_set())
            st_del, _, _ = _http_req(
                mcp_port,
                "DELETE",
                "/mcp",
                token=self.backend_token,
                headers={"Mcp-Session-Id": backend_sid},
            )
            self.assertEqual(st_del, 204)
            self.assertTrue(b_rec["cancel_event"].is_set())
        finally:
            mcp_srv.shutdown()
            mcp_srv.server_close()

    def test_service_mcp_state_flag_log_rotation_and_svc_cleanup(self):
        # 1. service.components passes --state to handoff_mcp serve-http.
        fake_args = types.SimpleNamespace(
            state=self.state,
            port=8765,
            catalog=self.state / "catalog.json",
            worker=["backend=codex"],
            worker_catalog=(),
            auto_discover_agents=False,
            feishu_config=None,
            mobile_config=None,
            model_gateway_config=None,
            model_gateway_port=8770,
            mcp_http_port=8778,
            saber_port=None,
            saber_enable=False,
            saber_form="knight",
            node_id="",
            node_name="",
            role_title="",
            visual_preset="",
            pair=None,
            handoff_listen=(),
            operation="run",
        )
        specs = service.components(fake_args)
        mcp_argv = specs.get("mcp-http")
        self.assertIsNotNone(mcp_argv, "Expected mcp-http component in service.components()")
        self.assertIn("--state", mcp_argv)
        idx = mcp_argv.index("--state")
        self.assertEqual(Path(mcp_argv[idx + 1]), self.state)

        # 2. Single-writer _RotatingLogWriter + _WriterStreamProxy rotates cleanly on Windows
        #    (max_bytes has a 4096-byte safety floor, so write > 5 KiB across both paths).
        log_path = self.state / "logs" / "service.log"
        writer = service._RotatingLogWriter(log_path, max_bytes=4096, backups=2)
        proxy = service._WriterStreamProxy(writer, label="supervisor")
        try:
            for i in range(40):
                writer.write_line("relay", f"line-{i}-" + ("x" * 100))
                proxy.write(f"proxy-{i}-" + ("y" * 80) + "\n")
            proxy.flush()
        finally:
            writer.close()
        self.assertTrue(log_path.is_file())
        self.assertTrue(log_path.with_name("service.log.1").is_file())

        # 3. cleanup_stale_svc_tempdirs cleans stale empty & listening-only .svc-* dirs safely.
        stale_empty = self.state / ".svc-stale-empty"
        stale_empty.mkdir()
        stale_listening = self.state / ".svc-stale-listen"
        stale_listening.mkdir()
        (stale_listening / "listening").write_text("8765", encoding="utf-8")
        active_dir = self.state / ".svc-active-now"
        active_dir.mkdir()
        (active_dir / "listening").write_text("8765", encoding="utf-8")
        non_empty_custom = self.state / ".svc-keep-custom"
        non_empty_custom.mkdir()
        (non_empty_custom / "important.dat").write_text("keep", encoding="utf-8")

        removed = service.cleanup_stale_svc_tempdirs(self.state, active_dir=active_dir)
        self.assertEqual(removed, 2)
        self.assertFalse(stale_empty.exists())
        self.assertFalse(stale_listening.exists())
        self.assertTrue(active_dir.exists())
        self.assertTrue(non_empty_custom.exists())

    def test_enrollment_tls_material_without_openssl_cli(self):
        cert_state = self.state / "enroll-no-openssl"
        cert_state.mkdir(parents=True, exist_ok=True)
        with mock.patch("shutil.which", return_value=None):
            enrollment.tls_material(cert_state, "127.0.0.1")
        ca_cert = cert_state / "pickup" / "ca.pem"
        leaf_cert = cert_state / "server.pem"
        leaf_key = cert_state / "server.key"
        self.assertTrue(ca_cert.is_file())
        self.assertTrue(leaf_cert.is_file())
        self.assertTrue(leaf_key.is_file())

        # Real TLS server SSLContext must accept the generated certificate & key pair.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(leaf_cert), keyfile=str(leaf_key))

    def test_no_bare_os_replace_in_owned_desk_modules(self):
        owned_files = (
            "admin.py",
            "allowances.py",
            "auto_discovery.py",
            "context_inspector.py",
            "e2ee.py",
            "email_bridge.py",
            "enrollment.py",
            "handoff_mcp.py",
            "member_registry.py",
            "model_config.py",
            "owner.py",
            "server.py",
            "server_auth.py",
            "server_routes_nodes.py",
            "server_routes_tasks.py",
            "service.py",
            "store.py",
            "windows_startup.py",
            "worker.py",
        )
        for rel in owned_files:
            text = (REPO_ROOT / "desk" / rel).read_text(encoding="utf-8")
            self.assertNotIn(
                "os.replace(",
                text,
                f"Found bare os.replace( in desk/{rel}; use desk.fs_compat.atomic_replace",
            )

    def test_trusted_proxy_hosts_allowlist_requires_loopback_client(self) -> None:
        import os
        from desk.server_auth import is_valid_host_header

        old = os.environ.get("AVALON_TRUSTED_HOSTS")
        try:
            os.environ.pop("AVALON_TRUSTED_HOSTS", None)
            self.assertFalse(
                is_valid_host_header(
                    "node.example.ts.net", bind_host="127.0.0.1", client_ip="127.0.0.1"
                )
            )
            os.environ["AVALON_TRUSTED_HOSTS"] = "node.example.ts.net, *.wild.ts.net"
            # Exact hostname from loopback reverse proxy (e.g. tailscale serve) is allowed
            self.assertTrue(
                is_valid_host_header(
                    "node.example.ts.net:443", bind_host="127.0.0.1", client_ip="127.0.0.1"
                )
            )
            self.assertTrue(
                is_valid_host_header(
                    "node.example.ts.net", bind_host="127.0.0.1", client_ip="::1"
                )
            )
            # Wildcards, unlisted domains, and non-loopback client IPs remain blocked
            self.assertFalse(
                is_valid_host_header(
                    "a.wild.ts.net", bind_host="127.0.0.1", client_ip="127.0.0.1"
                )
            )
            self.assertFalse(
                is_valid_host_header(
                    "evil.example.ts.net", bind_host="127.0.0.1", client_ip="127.0.0.1"
                )
            )
            self.assertFalse(
                is_valid_host_header(
                    "node.example.ts.net", bind_host="127.0.0.1", client_ip="10.0.0.5"
                )
            )
        finally:
            if old is None:
                os.environ.pop("AVALON_TRUSTED_HOSTS", None)
            else:
                os.environ["AVALON_TRUSTED_HOSTS"] = old


if __name__ == "__main__":
    unittest.main()
