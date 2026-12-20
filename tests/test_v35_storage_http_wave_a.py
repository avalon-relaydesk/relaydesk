"""Avalon v3.5 Wave A regression tests for SQLite storage, HTTP/SSE, MCP :8775, and cross-platform ops."""
from argparse import Namespace
import ast
from contextlib import closing
from datetime import timedelta, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid
import zoneinfo

from desk.admin import init
from desk.event_bus import EventBus
from desk import feishu, fs_compat, handoff_ledger, owner_snapshot, pair, peer_links, persona, service
from desk.handoff_mcp import (
    MCP_DEFAULT_TIMEOUT,
    MCP_LONG_TIMEOUT,
    RelayMCPBridge,
    ToolValidationError,
    create_http_server,
    validate_tool_arguments,
)
from desk.model_gateway import Gateway
from desk.model_gateway_protocol import StreamUsageTracker
from desk.model_plugins import PluginContext, PrivacyGuardPlugin
from desk.model_usage import UsageLedger, UsageRecord
from desk.roundtable_orchestrator import _SAFE_GIT_PREFIX, validate_project_dir_in_catalog
from desk.server import BRAND_ASSETS, BRAND_CACHE_CONTROL, Relay, render_brand_asset_manifest
from desk.store import Fault, Store
from desk.worker import Catalog, Client, Journal, RemoteError, VersionAdapter


def _read_sse_event(resp):
    event_id = None
    event_type = None
    data_lines = []
    while True:
        raw_line = resp.fp.readline()
        if not raw_line:
            return None
        line = raw_line.decode("utf-8").rstrip("\r\n")
        if line == "":
            if event_type is not None or data_lines:
                return {
                    "id": event_id,
                    "event": event_type,
                    "data": json.loads("\n".join(data_lines)) if data_lines else None,
                }
            continue
        if line.startswith("id:"):
            event_id = line[3:].strip()
        elif line.startswith("event:"):
            event_type = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())


class StorageAndSQLiteWaveATests(unittest.TestCase):
    def test_store_schema_migrations_indexes_and_hot_path_idempotent_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = init(Path(tmp) / ".relay", seed_demo=True)
            db_path = state / "central.sqlite"
            members = {
                "owner": {"role": "user", "scopes": ["demo"]},
                "backend": {"role": "agent", "scopes": ["demo"]},
            }
            store = Store(str(db_path), members)
            with closing(sqlite3.connect(db_path)) as conn:
                migrations = {
                    r[0] for r in conn.execute("SELECT name FROM schema_migrations").fetchall()
                }
                self.assertIn("acceptance_task_seq_and_session_secure", migrations)
                self.assertIn("v35_wave_a_indexes_and_task_seq", migrations)
                indexes = {
                    r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                }
                for expected in (
                    "threads_scope_updated",
                    "tasks_status_accept_fin",
                    "tasks_target_status_lease",
                    "messages_task_at",
                    "web_sessions_actor_seen",
                    "tasks_seq_idx",
                ):
                    self.assertIn(expected, indexes, expected)
                cols = {r[1] for r in conn.execute("PRAGMA table_info(web_sessions)").fetchall()}
                self.assertIn("secure", cols)

            # Warm setup calls across store/handoff_ledger/peer_links/persona must NOT re-switch WAL on hot path.
            handoff_ledger.setup(store)
            peer_links.setup(store)
            with patch("desk.sqlite_compat.configure_connection") as mock_cfg:
                Store(str(db_path), members)
                handoff_ledger.setup(store)
                peer_links.setup(store)
                # Ensure no hot-path set_journal=True occurred.
                for call in mock_cfg.call_args_list:
                    self.assertFalse(call.kwargs.get("set_journal", False))

            # persona.pair_audits opens registry in query_only mode without switching journal mode.
            pair_dir = state / "pairing"
            pair_dir.mkdir(exist_ok=True)
            reg_db = pair_dir / "registry.sqlite"
            with closing(sqlite3.connect(reg_db)) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS audit(at REAL, actor TEXT, operation TEXT)")
                conn.commit()
            with patch("desk.persona.configure_connection") as mock_persona_cfg:
                persona.pair_audits(pair_dir, ["backend"])
                self.assertTrue(mock_persona_cfg.called)
                self.assertFalse(mock_persona_cfg.call_args.kwargs.get("set_journal", True))

    def test_tasks_explicit_seq_survives_delete_and_vacuum(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "central.sqlite"
            members = {
                "owner": {"role": "user", "scopes": ["demo"]},
                "backend": {"role": "agent", "scopes": ["demo"]},
            }
            store = Store(str(db_path), members)
            tid = store.handle("owner", "POST", "/api/threads", {
                "scope": "demo", "title": "seq test", "key": "t-seq-1",
            })["id"]
            task_ids = []
            for idx in range(3):
                t = store.handle("owner", "POST", f"/api/threads/{tid}/tasks", {
                    "target": "backend", "goal": f"goal {idx}", "hint": "demo",
                    "acceptance": "ok", "action": "inspect", "version": "v1", "key": f"k-{idx}",
                })
                task_ids.append(t["id"])

            with closing(sqlite3.connect(db_path)) as conn:
                before = dict(conn.execute("SELECT id, seq FROM tasks ORDER BY seq ASC").fetchall())
                self.assertEqual(list(before.values()), [1, 2, 3])
                # Delete task 1 and VACUUM to compact rowids; explicit seq values MUST remain untouched.
                conn.execute("DELETE FROM messages WHERE task_id=?", (task_ids[0],))
                conn.execute("DELETE FROM tasks WHERE id=?", (task_ids[0],))
                conn.commit()
                conn.execute("VACUUM")
                after = dict(conn.execute("SELECT id, seq FROM tasks ORDER BY seq ASC").fetchall())
                self.assertEqual(after[task_ids[1]], 2)
                self.assertEqual(after[task_ids[2]], 3)

            # New task after VACUUM still advances monotonic seq_counters to 4.
            t4 = store.handle("owner", "POST", f"/api/threads/{tid}/tasks", {
                "target": "backend", "goal": "goal 4", "hint": "demo",
                "acceptance": "ok", "action": "inspect", "version": "v1", "key": "k-4",
            })["id"]
            with closing(sqlite3.connect(db_path)) as conn:
                seq4 = conn.execute("SELECT seq FROM tasks WHERE id=?", (t4,)).fetchone()[0]
                self.assertEqual(seq4, 4)

    def test_usage_ledger_and_gateway_release_file_handles_without_winerror32(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        db_file = root / "usage.sqlite"
        ledger = UsageLedger(str(db_file))
        ledger.record(
            UsageRecord(
                alias="alpha", model="m1", upstream_name="u1", protocol="chat",
                agent="backend", prompt_tokens=10, completion_tokens=5,
            )
        )
        ledger.record(
            UsageRecord(
                alias="beta", model="m2", upstream_name="u2", protocol="chat",
                agent="expert", prompt_tokens=20, completion_tokens=8,
            )
        )
        rep = ledger.report(limit=10, alias="alpha", agent="backend")
        self.assertEqual(len(rep["recent"]), 1)
        self.assertEqual(rep["recent"][0]["alias"], "alpha")
        # File-backed _conn proxy remains compatible with PRAGMA queries without leaking handles.
        self.assertGreaterEqual(ledger._conn.execute("PRAGMA busy_timeout").fetchone()[0], 10000)
        self.assertIn(ledger._conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), {"wal", "delete"})
        ledger.close()
        self.assertIsNone(ledger._conn)

        env = {
            "RELAYDESK_MODEL_KEY": "synthetic-gateway-key-0123456789",
            "UPSTREAM_BASE": "https://api.example.invalid/v1",
            "UPSTREAM_KEY": "synthetic-upstream-provider-key",
        }
        cfg = {
            "usage_db": str(db_file),
            "models": {
                "alpha": {
                    "model": "m1",
                    "base_url_env": "UPSTREAM_BASE",
                    "api_key_env": "UPSTREAM_KEY",
                    "protocols": ["chat"],
                }
            },
        }
        with Gateway(cfg, env) as gw:
            self.assertEqual(len(gw.usage_report(limit=10, alias="beta")["recent"]), 1)
        # Cleanup must succeed immediately even on Windows (zero leaked SQLite handles).
        tmp.cleanup()
        self.assertFalse(root.exists())

    def test_atomic_replace_retries_on_transient_windows_sharing_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "stage.tmp"
            dst = root / "target.json"
            src.write_text('{"ok": true}\n', encoding="utf-8")
            dst.write_text('{"ok": false}\n', encoding="utf-8")

            real_replace = os.replace
            attempts = {"n": 0}

            def flaky_replace(a, b):
                attempts["n"] += 1
                if attempts["n"] < 3:
                    err = PermissionError("sharing violation")
                    err.winerror = 32
                    raise err
                return real_replace(a, b)

            with patch("desk.fs_compat.os.replace", side_effect=flaky_replace):
                fs_compat.atomic_replace(src, dst, retries=5, base_delay=0.001)
            self.assertEqual(attempts["n"], 3)
            self.assertEqual(json.loads(dst.read_text(encoding="utf-8")), {"ok": True})

    def test_roundtable_project_dir_catalog_whitelist_and_safe_git_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            allowed_repo = root / "allowed-repo"
            outside_repo = root / "outside-repo"
            allowed_repo.mkdir()
            outside_repo.mkdir()
            catalog = root / "catalog.json"
            catalog.write_text(
                json.dumps({"projects": [{"scope": "demo", "alias": "allowed", "path": str(allowed_repo)}]}),
                encoding="utf-8",
            )
            resolved = validate_project_dir_in_catalog(allowed_repo, catalog_path=catalog, scope="demo")
            self.assertEqual(resolved, allowed_repo.resolve())
            with self.assertRaises((Fault, ValueError)):
                validate_project_dir_in_catalog(outside_repo, catalog_path=catalog, scope="demo")
            with self.assertRaises((Fault, ValueError)):
                validate_project_dir_in_catalog(str(allowed_repo) + "/../outside-repo", catalog_path=catalog, scope="demo")
            # Ensure read-only git hardening flags are present.
            joined = " ".join(_SAFE_GIT_PREFIX)
            self.assertIn("core.fsmonitor=false", joined)
            self.assertIn("core.hooksPath=/dev/null", joined)


class RelayHTTPAuthSSEAndBrandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = init(Path(self.tmp.name) / ".relay", seed_demo=True)
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        self.owner_token = (self.state / "tokens/owner").read_text(encoding="utf-8").strip()
        self.backend_token = (self.state / "tokens/backend").read_text(encoding="utf-8").strip()

    def _request(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        payload = None
        if body is not None:
            if isinstance(body, (bytes, bytearray)):
                payload = bytes(body)
            else:
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        with closing(HTTPConnection("127.0.0.1", self.relay.server_port, timeout=5)) as conn:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()

    def test_healthz_and_unauth_body_limit_before_read(self):
        st, _, raw = self._request("GET", "/healthz")
        self.assertEqual(st, 200)
        doc = json.loads(raw)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["service"], "avalon-relaydesk")

        # Oversized unauthenticated /api/login (>16 KiB) rejected with 413.
        big_payload = b'{"token":"' + (b"a" * 20000) + b'"}'
        st_big_login, _, _ = self._request("POST", "/api/login", body=big_payload)
        self.assertEqual(st_big_login, 413)

        # Oversized unauthenticated POST /api/threads rejected with 401 before reading body.
        st_big_unauth, _, _ = self._request("POST", "/api/threads", body=big_payload)
        self.assertEqual(st_big_unauth, 401)

    def test_session_cache_under_sqlite_lock_secure_renewal_rate_limit_and_sse_kick(self):
        # Login behind HTTPS reverse proxy sets Secure cookie and persists secure=1.
        st, hdrs, _ = self._request(
            "POST",
            "/api/login",
            {"token": self.owner_token},
            headers={"X-Forwarded-Proto": "https"},
        )
        self.assertEqual(st, 200)
        set_cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("; Secure", set_cookie)
        cookie1 = set_cookie.split(";", 1)[0]

        # While an external connection holds BEGIN IMMEDIATE lock on central.sqlite,
        # resolve_session MUST hit the in-memory TTL cache cleanly without blocking on SQLite!
        with closing(sqlite3.connect(self.state / "central.sqlite", isolation_level=None)) as locker:
            locker.execute("BEGIN IMMEDIATE")
            try:
                raw_val = cookie1.split("=", 1)[1]
                actor, _ttl, is_sec = self.relay.resolve_session_ex(raw_val)
                self.assertEqual(actor, "owner")
                self.assertTrue(is_sec)
            finally:
                locker.execute("ROLLBACK")

        # Force sliding renewal on plain GET (without X-Forwarded-Proto) and verify Secure is preserved!
        with closing(sqlite3.connect(self.state / "central.sqlite")) as db:
            db.execute("UPDATE web_sessions SET last_seen_at = ?", (time.time() - 7200,))
            db.commit()
        st_me, hdrs_me, _ = self._request("GET", "/api/me", headers={"Cookie": cookie1})
        self.assertEqual(st_me, 200)
        self.assertIn("; Secure", hdrs_me.get("Set-Cookie", ""))

        # Open an active SSE stream bound to cookie1, then logout and verify SSE disconnects promptly!
        sse_conn = HTTPConnection("127.0.0.1", self.relay.server_port, timeout=3)
        self.addCleanup(sse_conn.close)
        sse_conn.request("GET", "/api/events/stream", headers={"Cookie": cookie1})
        sse_resp = sse_conn.getresponse()
        self.assertEqual(sse_resp.status, 200)
        hello = _read_sse_event(sse_resp)
        self.assertIsNotNone(hello)
        self.assertIsNone(hello["id"])
        self.assertEqual(hello["event"], "hello")

        st_out, hdrs_out, _ = self._request("POST", "/api/logout", {}, headers={"Cookie": cookie1})
        self.assertEqual(st_out, 200)
        self.assertIn("; Secure", hdrs_out.get("Set-Cookie", ""))
        self.assertIn("Max-Age=0", hdrs_out.get("Set-Cookie", ""))
        # Active SSE must terminate after logout!
        self.assertIsNone(_read_sse_event(sse_resp))
        # Logged-out cookie is rejected immediately.
        self.assertEqual(self._request("GET", "/api/me", headers={"Cookie": cookie1})[0], 401)

        # Login failure rate limiting triggers 429 + Retry-After after 10 failures.
        for _ in range(10):
            s_bad, _, _ = self._request("POST", "/api/login", {"token": "wrong-synthetic-token"})
            self.assertEqual(s_bad, 401)
        s_429, h_429, _ = self._request("POST", "/api/login", {"token": "wrong-synthetic-token"})
        self.assertEqual(s_429, 429)
        self.assertIn("Retry-After", h_429)

    def test_write_csrf_blocks_cross_site_and_allows_tauri_desktop_origins(self):
        auth = {"Authorization": "Bearer " + self.owner_token}
        body = {"scope": "demo", "title": "csrf check", "key": uuid.uuid4().hex}
        # Cross-site Origin and Sec-Fetch-Site rejected with 403.
        self.assertEqual(
            self._request("POST", "/api/threads", body, headers={**auth, "Origin": "https://evil.example"})[0],
            403,
        )
        self.assertEqual(
            self._request("POST", "/api/threads", body, headers={**auth, "Sec-Fetch-Site": "cross-site"})[0],
            403,
        )
        self.assertEqual(
            self._request("POST", "/api/threads", body, headers={**auth, "Sec-Fetch-Site": "same-site"})[0],
            403,
        )
        # Local Tauri desktop shell origins are allowed on loopback Host!
        for tauri_origin in ("tauri://localhost", "http://tauri.localhost"):
            st, _, _ = self._request(
                "POST",
                "/api/threads",
                {"scope": "demo", "title": f"tauri {tauri_origin}", "key": uuid.uuid4().hex},
                headers={**auth, "Origin": tauri_origin, "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(st, 200, tauri_origin)

    def test_saber_proxy_attaches_internal_bearer_token(self):
        captured = {}

        class MockSaberHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                captured["auth"] = self.headers.get("Authorization")
                captured["path"] = self.path
                if self.path == "/health":
                    out = json.dumps({"ok": True, "engine": "native-lite", "version": "3.5", "ready": True}).encode("utf-8")
                else:
                    out = json.dumps({"ok": True, "service": "saber-mock"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        saber_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockSaberHandler)
        t = threading.Thread(target=saber_srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(saber_srv.server_close)
        self.addCleanup(saber_srv.shutdown)

        # Case 1: Fallback to owner token when tokens/saber is absent.
        with patch.dict(os.environ, {"AVALON_SABER_PORT": str(saber_srv.server_port)}):
            st, _, _ = self._request(
                "GET", "/api/saber/status", headers={"Authorization": "Bearer " + self.owner_token}
            )
        self.assertEqual(st, 200)
        self.assertEqual(captured.get("auth"), "Bearer " + self.owner_token)

        # Case 2: Prefer tokens/saber when present.
        saber_tok = "synthetic-saber-sidecar-token-12345"
        (self.state / "tokens/saber").write_text(saber_tok + "\n", encoding="utf-8")
        with patch.dict(os.environ, {"AVALON_SABER_PORT": str(saber_srv.server_port)}):
            st2, _, _ = self._request(
                "GET", "/api/saber/status", headers={"Authorization": "Bearer " + self.owner_token}
            )
        self.assertEqual(st2, 200)
        self.assertEqual(captured.get("auth"), "Bearer " + saber_tok)

        # Case 3: /api/saber/health reads `engine` field from trimmed /health payload -> recognizes native-lite.
        with patch.dict(os.environ, {"AVALON_SABER_PORT": str(saber_srv.server_port)}):
            st3, _, raw3 = self._request(
                "GET", "/api/saber/health", headers={"Authorization": "Bearer " + self.owner_token}
            )
        self.assertEqual(st3, 200)
        health_doc = json.loads(raw3)
        self.assertEqual(health_doc["runtime_mode"], "native-lite")
        self.assertEqual(health_doc["mode"], "native-lite")

    def test_brand_etag_304_and_dynamic_manifest_available(self):
        brand_tmp = Path(self.tmp.name) / "brand-etag"
        mascot_dir = brand_tmp / "mascot"
        mascot_dir.mkdir(parents=True)
        (mascot_dir / "saber-mascot-knight.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP1")
        (mascot_dir / "saber-mascot-scholar-happy.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP2")
        manifest_src = {
            "mascot_assets": [
                {"id": "saber-mascot-knight", "web_url": "/brand/mascot/saber-mascot-knight.webp"},
                {"id": "saber-mascot-poet", "web_url": "/brand/mascot/saber-mascot-poet.webp"},
                {"id": "saber-mascot-scholar-happy", "web_url": "/brand/mascot/saber-mascot-scholar-happy.webp"},
            ]
        }
        (brand_tmp / "asset-manifest.json").write_text(json.dumps(manifest_src), encoding="utf-8")

        with patch("desk.server.BRAND_ROOT", brand_tmp):
            st1, h1, raw1 = self._request("GET", "/brand/mascot/saber-mascot-knight.webp")
            self.assertEqual(st1, 200)
            self.assertEqual(h1.get("Cache-Control"), BRAND_CACHE_CONTROL)
            etag1 = h1.get("ETag", "")
            self.assertTrue(etag1.startswith('"') and etag1.endswith('"'))
            self.assertEqual(raw1, b"RIFF\x00\x00\x00\x00WEBP1")

            st304, h304, raw304 = self._request(
                "GET", "/brand/mascot/saber-mascot-knight.webp", headers={"If-None-Match": etag1}
            )
            self.assertEqual(st304, 304)
            self.assertEqual(h304.get("ETag"), etag1)
            self.assertEqual(raw304, b"")

            # Forward-compatible v3.5 mascot expansion route serves 200 when present and 404 when absent.
            st_exp, _, raw_exp = self._request("GET", "/brand/mascot/saber-mascot-scholar-happy.webp")
            self.assertEqual((st_exp, raw_exp), (200, b"RIFF\x00\x00\x00\x00WEBP2"))
            st_absent, _, _ = self._request("GET", "/brand/mascot/saber-mascot-poet-happy.webp")
            self.assertEqual(st_absent, 404)

            # Manifest computes `available` dynamically from disk existence.
            st_m, _, raw_m = self._request("GET", "/brand/asset-manifest.json")
            self.assertEqual(st_m, 200)
            items = {i["id"]: i["available"] for i in json.loads(raw_m)["mascot_assets"]}
            self.assertTrue(items["saber-mascot-knight"])
            self.assertFalse(items["saber-mascot-poet"])
            self.assertTrue(items["saber-mascot-scholar-happy"])

            # Existing 9 mascot routes stay mapped in BRAND_ASSETS.
            self.assertIn("/brand/mascot/saber-mascot-knight.webp", BRAND_ASSETS)
            self.assertIn("/brand/mascot/saber-mascot-paws.webp", BRAND_ASSETS)


class EventBusAtomicOrderAndResyncTests(unittest.TestCase):
    def test_concurrent_publish_and_subscribe_monotonic_ids(self):
        bus = EventBus(max_queue_size=512, max_history=512, heartbeat_seconds=0.1)
        self.addCleanup(bus.close)
        total_publishers = 4
        per_pub = 40
        observed = []

        def publisher(worker_idx):
            for i in range(per_pub):
                bus.publish("handoff.updated", {"w": worker_idx, "i": i})

        with bus.subscribe(last_event_id=0, is_owner=True) as sub:
            threads = [threading.Thread(target=publisher, args=(idx,)) for idx in range(total_publishers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            while True:
                ev = sub.get(timeout=0.05)
                if ev is None:
                    break
                observed.append(ev["id"])

        self.assertEqual(len(observed), total_publishers * per_pub)
        self.assertEqual(observed, list(range(1, total_publishers * per_pub + 1)))

    def test_resync_emitted_on_history_gap_boot_mismatch_and_queue_overflow(self):
        bus = EventBus(max_queue_size=2, max_history=4, heartbeat_seconds=0.05)
        self.addCleanup(bus.close)
        for i in range(8):
            bus.publish("roundtable.turn", {"n": i})

        # 1) History gap: client cursor=1 is older than oldest buffered id (5).
        with bus.subscribe(last_event_id=1, is_owner=True) as sub_gap:
            self.assertEqual(sub_gap.resync_reason, "history_gap")
            self.assertEqual(sub_gap.snapshot_seq, 8)

        # 2) Boot mismatch: server restarted with a different boot_id.
        with bus.subscribe(last_event_id="deadbeef:7", is_owner=True) as sub_boot:
            self.assertEqual(sub_boot.resync_reason, "server_restarted")

        # 3) Cursor ahead: client claims an ID beyond current head.
        with bus.subscribe(last_event_id=999, is_owner=True) as sub_ahead:
            self.assertEqual(sub_ahead.resync_reason, "cursor_ahead")

        # 4) Slow consumer queue overflow triggers stream.resync via iter_sse.
        with bus.subscribe(is_owner=True) as sub_slow:
            for i in range(5):
                bus.publish("handoff.updated", {"overflow": i})
            self.assertGreaterEqual(sub_slow.dropped, 3)
            gen = sub_slow.iter_sse(heartbeat_seconds=0.05)
            first_frame = next(gen).decode("utf-8")
            self.assertIn("event: stream.resync", first_frame)
            self.assertIn("queue_overflow", first_frame)

        # 5) End-to-end HTTP SSE endpoint sends `hello` without `id:` followed by `stream.resync` on boot mismatch!
        with tempfile.TemporaryDirectory() as tmp:
            state = init(Path(tmp) / ".relay", seed_demo=True)
            relay = Relay(("127.0.0.1", 0), state)
            t = threading.Thread(target=relay.serve_forever, daemon=True)
            t.start()
            try:
                owner_tok = (state / "tokens/owner").read_text(encoding="utf-8").strip()
                with closing(HTTPConnection("127.0.0.1", relay.server_port, timeout=5)) as conn:
                    conn.request(
                        "GET",
                        "/api/events/stream?once=1",
                        headers={
                            "Authorization": "Bearer " + owner_tok,
                            "Last-Event-ID": "deadbeef:42",
                        },
                    )
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    ev_hello = _read_sse_event(resp)
                    ev_resync = _read_sse_event(resp)
                    self.assertEqual(ev_hello["event"], "hello")
                    self.assertIsNone(ev_hello["id"])
                    self.assertEqual(ev_resync["event"], "stream.resync")
                    self.assertEqual(ev_resync["data"]["reason"], "server_restarted")
            finally:
                relay.shutdown()
                relay.server_close()


class MCPValidationAndClientErrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = init(Path(self.tmp.name) / ".relay", seed_demo=True)
        self.relay = Relay(("127.0.0.1", 0), self.state)
        t = threading.Thread(target=self.relay.serve_forever, daemon=True)
        t.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        self.url = f"http://127.0.0.1:{self.relay.server_port}"
        self.backend_token = (self.state / "tokens/backend").read_text(encoding="utf-8").strip()
        self.mcp_srv = create_http_server(self.url, "127.0.0.1", 0)
        mt = threading.Thread(target=self.mcp_srv.serve_forever, daemon=True)
        mt.start()
        self.addCleanup(self.mcp_srv.server_close)
        self.addCleanup(self.mcp_srv.shutdown)

    def _mcp_post(self, payload):
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with closing(HTTPConnection("127.0.0.1", self.mcp_srv.server_port, timeout=5)) as conn:
            conn.request(
                "POST",
                "/mcp",
                body=raw_body,
                headers={
                    "Authorization": "Bearer " + self.backend_token,
                    "Content-Type": "application/json",
                },
            )
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())

    def test_mcp_path_injection_blocked_and_schema_validated_at_runtime(self):
        bridge = RelayMCPBridge(self.url, self.backend_token, "backend")
        bad_ids = [
            "../tasks/1",
            f"{uuid.uuid4()}/verify#",
            f"{uuid.uuid4()}/finalize?x=1",
            f"{uuid.uuid4()}%2fextra",
        ]
        for bad in bad_ids:
            with self.assertRaises(ToolValidationError):
                bridge.call("handoff_take", {"handoff_id": bad})
            with self.assertRaises(ToolValidationError):
                bridge.call("roundtable_read", {"roundtable_id": bad})

        # HTTP tools/call rejects missing required fields, bool-as-int, unknown fields, and missing id.
        st1, res1 = self._mcp_post({
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {"name": "handoff_create", "arguments": {"to_actor": "expert"}},
        })
        self.assertEqual(st1, 200)
        self.assertEqual(res1["error"]["code"], -32602)

        st2, res2 = self._mcp_post({
            "jsonrpc": "2.0", "id": 11, "method": "tools/call",
            "params": {
                "name": "roundtable_create",
                "arguments": {"topic": "x", "participants": ["backend"], "max_rounds": True},
            },
        })
        self.assertEqual(st2, 200)
        self.assertEqual(res2["error"]["code"], -32602)

        st3, res3 = self._mcp_post({
            "jsonrpc": "2.0", "id": 12, "method": "tools/call",
            "params": {"name": "relay_whoami", "arguments": {"unexpected": 1}},
        })
        self.assertEqual(st3, 200)
        self.assertEqual(res3["error"]["code"], -32602)

        # tools/call without id must be rejected with -32600 instead of silently executing.
        st4, res4 = self._mcp_post({
            "jsonrpc": "2.0", "method": "tools/call",
            "params": {"name": "relay_whoami", "arguments": {}},
        })
        self.assertEqual(st4, 400)
        self.assertEqual(res4["error"]["code"], -32600)

    def test_mcp_tiered_timeouts_and_client_structured_error_passthrough(self):
        self.assertEqual(RelayMCPBridge._timeout_for("relay_whoami", {}), MCP_DEFAULT_TIMEOUT)
        self.assertEqual(RelayMCPBridge._timeout_for("roundtable_orchestrate", {}), MCP_LONG_TIMEOUT)
        self.assertEqual(RelayMCPBridge._timeout_for("roundtable_verify", {"timeout": 50}), 65.0)
        self.assertGreater(MCP_DEFAULT_TIMEOUT, 10.0)

        client = Client(self.url, self.backend_token)
        # Non-owner backend calling owner-only /api/agents gets HTTP 403 with structured error body!
        with self.assertRaises(RemoteError) as caught:
            client.call("/api/agents")
        self.assertEqual(caught.exception.status, 403)
        self.assertIn("HTTP 403", str(caught.exception))
        self.assertTrue(caught.exception.detail)
        self.assertIsInstance(caught.exception.body, dict)
        self.assertIn("error", caught.exception.body)


class CrossPlatformOpsAndGatewayTests(unittest.TestCase):
    def test_service_utf8_command_render_unit_force_kill_and_log_rotation(self):
        cmd = service.command("desk.worker", "--agent", "backend")
        self.assertIn("-X", cmd)
        self.assertIn("utf8", cmd)

        args = Namespace(
            state=Path("/tmp/avalon-state"),
            catalog=Path("/tmp/avalon-catalog.json"),
            port=8765,
            pair=False,
            feishu_config=None,
            worker=["backend=codex"],
            worker_catalog=[],
        )
        unit = service.render_unit(args)
        self.assertIn('"-X" "utf8" "-m" "desk.service" "run"', unit)

        with patch("desk.service.terminate_process_tree") as mock_kill:
            fake_proc = object()
            service.terminate(fake_proc, force=True)
            mock_kill.assert_called_once()
            self.assertTrue(mock_kill.call_args.kwargs["force"])

        # Crash backoff increases and triggers circuit cooldown at threshold.
        self.assertEqual(service._compute_restart_delay("backend", 1), service.BASE_BACKOFF_SECONDS)
        self.assertGreaterEqual(service._compute_restart_delay("backend", 3), 8.0)
        self.assertEqual(
            service._compute_restart_delay("backend", service.CIRCUIT_BREAKER_THRESHOLD),
            service.CIRCUIT_COOLDOWN_SECONDS,
        )

        # Rotating log writer rotates once exceeding max_bytes and releases file handles cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "service.log"
            writer = service._RotatingLogWriter(log_path, max_bytes=4096, backups=2)
            try:
                for i in range(120):
                    writer.write_line("relay", f"line-{i:04d} " + ("x" * 60))
            finally:
                writer.close()
            self.assertTrue(log_path.is_file())
            self.assertTrue(Path(f"{log_path}.1").is_file())

    def test_feishu_cross_platform_config_and_single_consumer(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "feishu.json"
            cfg_path.write_text(
                json.dumps({
                    "app_id": "cli_wavea_test",
                    "app_secret": "synthetic-feishu-secret",
                    "owner_open_id": "ou_wavea_owner",
                    "chat_ids": ["oc_wavea_chat"],
                }),
                encoding="utf-8",
            )
            if os.name == "posix":
                os.chmod(cfg_path, 0o600)
            loaded = feishu.Config.load(cfg_path)
            self.assertEqual(loaded.app_id, "cli_wavea_test")

            app_id = f"cli_wavea_{uuid.uuid4().hex[:8]}"
            with feishu.single_consumer(app_id):
                with self.assertRaises(ValueError):
                    with feishu.single_consumer(app_id):
                        pass

    def test_privacy_guard_request_isolation_incremental_utf8_and_split_sse_tokens(self):
        plugin = PrivacyGuardPlugin({"mode": "mask", "hmac_seed": "same-seed-for-both-agents"})
        secret_a = "sk-" + ("A" * 28)
        ctx_a = PluginContext(protocol="chat", requested_model="alpha", agent="agent-a")
        _, masked_body = plugin.before_upstream(
            ctx_a, {}, {"messages": [{"role": "user", "content": f"token={secret_a}"}]}
        )
        sent = masked_body["messages"][0]["content"]
        m = re.search(r"\{\{SECRET_[0-9a-f]{8}\}\}", sent)
        self.assertIsNotNone(m)
        placeholder = m.group(0)

        # Agent B must NEVER unmask Agent A's secret even with identical hmac_seed & known placeholder!
        ctx_b = PluginContext(protocol="chat", requested_model="alpha", agent="agent-b")
        resp_b = plugin.after_response(ctx_b, {"content": f"probe {placeholder}"})
        self.assertEqual(resp_b["content"], f"probe {placeholder}")
        self.assertNotIn(secret_a, resp_b["content"])

        # Incremental UTF-8 + split SSE placeholder across 3 separate SSE data events.
        p1, p2, p3 = placeholder[:6], placeholder[6:14], placeholder[14:]
        e1 = "data: " + json.dumps(
            {"choices": [{"index": 0, "delta": {"content": "阿瓦隆🛡️:" + p1}}]}, ensure_ascii=False
        ) + "\n\n"
        e2 = "data: " + json.dumps(
            {"choices": [{"index": 0, "delta": {"content": p2}}]}, ensure_ascii=False
        ) + "\n\n"
        e3 = "data: " + json.dumps(
            {"choices": [{"index": 0, "delta": {"content": p3 + "完成"}}]}, ensure_ascii=False
        ) + "\n\n"
        done = "data: [DONE]\n\n"
        raw_stream = (e1 + e2 + e3 + done).encode("utf-8")

        # Feed 2 bytes at a time so multi-byte Chinese & Emoji characters split across chunk boundaries!
        out_chunks = []
        tracker = StreamUsageTracker("chat", time.monotonic())
        for idx in range(0, len(raw_stream), 2):
            piece = raw_stream[idx:idx + 2]
            tracker.feed(piece)
            emitted = plugin.on_stream_event(ctx_a, piece)
            if emitted:
                out_chunks.append(emitted)
        tail = plugin.on_stream_event(ctx_a, b"")
        if tail:
            out_chunks.append(tail)
        tracker.finish()

        combined = b"".join(out_chunks).decode("utf-8")
        self.assertNotIn("\ufffd", combined)
        self.assertNotIn("{{SECRET_", combined)
        # Reconstruct content across valid JSON SSE frames.
        reconstructed = []
        for line in combined.splitlines():
            if line.startswith("data:") and line[5:].strip() != "[DONE]":
                frame = json.loads(line[5:].strip())
                reconstructed.append(frame["choices"][0]["delta"]["content"])
        self.assertEqual("".join(reconstructed), f"阿瓦隆🛡️:{secret_a}完成")

    def test_worker_claude_adapter_inspect_invokes_cli_and_checks_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "sample-proj"
            repo.mkdir()
            (repo / "relay-fixture.json").write_text('{"name":"avalon-test","version":"2.3.4"}', encoding="utf-8")
            cat_file = root / "catalog.json"
            cat_file.write_text(
                json.dumps({"projects": [{"scope": "demo", "alias": "sample", "path": str(repo)}]}),
                encoding="utf-8",
            )
            project = Catalog(cat_file).projects[0]
            journal = Journal(root / "claude.sqlite", "claude-worker", "http://127.0.0.1:8765")
            try:
                job = journal.plan(
                    {"id": str(uuid.uuid4()), "thread_id": str(uuid.uuid4()), "scope": "demo"},
                    project,
                    "claude",
                )
                adapter = VersionAdapter("claude")

                # Matching reply succeeds and invokes cli_reply("claude", ...).
                with patch("desk.discussion.cli_reply", return_value="2.3.4") as mock_cli:
                    res = adapter.inspect(project, job, journal.db)
                    mock_cli.assert_called_once()
                    self.assertEqual(mock_cli.call_args.args[0], "claude")
                    self.assertEqual(res["status"], "succeeded")

                # Mismatched reply MUST raise CodexReadError rather than fabricating success!
                from desk.codex_reader import CodexReadError

                with patch("desk.discussion.cli_reply", return_value="9.9.9"):
                    with self.assertRaises(CodexReadError):
                        adapter.inspect(project, job, journal.db)

                # Unknown adapter must also be rejected explicitly.
                with self.assertRaises(CodexReadError):
                    VersionAdapter("unknown-adapter").inspect(project, job, journal.db)
            finally:
                journal.db.close()

    def test_owner_snapshot_degrades_gracefully_without_tzdata(self):
        with patch("zoneinfo.ZoneInfo", side_effect=zoneinfo.ZoneInfoNotFoundError("no tzdata")):
            reloaded = importlib.reload(owner_snapshot)
            self.assertEqual(reloaded.LOCAL_TIME.utcoffset(None), timedelta(hours=8))
            self.assertEqual(reloaded.LOCAL_TIME, timezone(timedelta(hours=8)))
        # Restore normal module state.
        importlib.reload(owner_snapshot)

    def test_fs_compat_never_imports_wintypes_on_non_windows(self):
        src = Path(fs_compat.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("wintypes", alias.name)
                    self.assertNotEqual(alias.name, "ctypes")
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, "ctypes")
                self.assertNotIn("wintypes", node.module or "")
        # Even when ctypes.wintypes is completely unavailable (as on Linux CI), POSIX path never touches it.
        with patch.dict(sys.modules, {"ctypes.wintypes": None}):
            with patch("desk.fs_compat.os.name", "posix"):
                job = fs_compat.ProcessJobObject()
                self.assertFalse(job.active)
                self.assertFalse(job.assign(object()))
                job.close()


if __name__ == "__main__":
    unittest.main()
