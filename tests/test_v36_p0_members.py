"""Regression and unit tests for v3.6 Phase 0 member fixes and MCP cleanup.

Covers:
1. desk/handoff_mcp.py: RelayMCPBridge.heartbeat() / HandoffBridge alias, rate-limited stderr
   warnings, serve_stdio_stdlib heartbeat thread never swallowing AttributeError/TypeError,
   and clean removal of the 4 team_* MCP tools while retaining all other MCP tools.
2. desk/server_auth.py: record_contact / record_presence broadcasting presence.seen on
   was_stale recovery (including publish=False), reload_identities() broadcasting
   members.updated only on real identities.json changes (and via hot-reload), and
   list_identities() default archived filtering.
3. desk/auto_discovery.py: desktop-app Antigravity auto-discovery registering identity
   with connection_mode="mcp_stdio" without spawning a headless CLI worker.
4. desk/admin.py: init() defaulting to owner-only (seed_demo=False, optional --seed-demo /
   include_saber), prune-demo dry-run vs --apply archiving legacy demo actors without
   touching protected/installed/active actors or SQLite history, and list_identities().
"""
from __future__ import annotations

from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from desk import admin, auto_discovery, handoff_mcp
from desk.handoff_mcp import (
    HandoffBridge,
    RelayMCPBridge,
    TOOL_NAMES,
    TOOLS,
    ToolValidationError,
    init_actor,
    serve_stdio_stdlib,
    validate_tool_arguments,
)
from desk.server import Relay
from desk.store import Store
from desk.worker import Client, RemoteError

REPO_ROOT = Path(__file__).resolve().parents[1]
REMOVED_TEAM_TOOLS = ("team_create", "team_status", "team_step_review", "team_advance")


def _drain_events(sub, timeout=0.05):
    items = []
    while True:
        ev = sub.get(timeout=timeout)
        if ev is None:
            return items
        items.append(ev)


class TestTask1HandoffMCPHeartbeatAndCleanup(unittest.TestCase):
    def test_team_tools_removed_and_core_tools_preserved(self):
        names = [tool["name"] for tool in TOOLS]
        self.assertEqual(len(names), len(set(names)))
        for removed in REMOVED_TEAM_TOOLS:
            self.assertNotIn(removed, names)
            self.assertNotIn(removed, TOOL_NAMES)
            self.assertNotIn(removed, handoff_mcp.TOOLS_BY_NAME)
            self.assertNotIn(removed, handoff_mcp.LONG_TIMEOUT_TOOLS)
            with self.assertRaises(ToolValidationError):
                validate_tool_arguments(removed, {})

        expected_retained = {
            "relay_whoami",
            "project_memory_list",
            "handoff_create",
            "handoff_inbox",
            "handoff_take",
            "handoff_request_context",
            "handoff_deliver_context",
            "handoff_finish",
            "roundtable_list",
            "roundtable_read",
            "roundtable_read_card",
            "roundtable_add_card",
            "roundtable_speak",
            "roundtable_create",
            "roundtable_orchestrate",
            "roundtable_verify",
            "roundtable_spawn_batch",
            "relay_list_members",
            "relay_list_threads",
            "relay_create_thread",
            "relay_dispatch_task",
            "relay_accept_task",
            "relay_cancel_task",
            "relay_retry_task",
        }
        self.assertTrue(expected_retained.issubset(TOOL_NAMES))

    def test_bridge_heartbeat_success_rate_limited_warning_and_no_swallow_programming_error(self):
        self.assertIs(HandoffBridge, RelayMCPBridge)
        bridge = RelayMCPBridge("http://127.0.0.1:8765", "synthetic-test-token-value-123456", "antigravity")
        calls = []

        def ok_call(route, data=None, *, timeout=10.0):
            calls.append((route, data, timeout))
            return {"id": "antigravity"}

        bridge.client.call = ok_call
        self.assertTrue(bridge.heartbeat())
        self.assertEqual(calls, [("/api/me", None, 5.0)])

        # Transient RemoteError / OSError returns False and rate-limits stderr warnings.
        def fail_remote(route, data=None, *, timeout=10.0):
            raise RemoteError("中继返回 HTTP 503", 503)

        bridge.client.call = fail_remote
        bridge._hb_warn_interval = 60.0
        stderr_buf = io.StringIO()
        with patch("desk.handoff_mcp.sys.stderr", stderr_buf):
            self.assertFalse(bridge.heartbeat())
            self.assertFalse(bridge.heartbeat())
            self.assertFalse(bridge.heartbeat())
        lines = [line for line in stderr_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn("heartbeat failed for antigravity", lines[0])
        self.assertIn("RemoteError", lines[0])

        # Once interval elapses, warning is emitted again.
        bridge._last_hb_warn_at = time.monotonic() - 120.0
        with patch("desk.handoff_mcp.sys.stderr", stderr_buf):
            self.assertFalse(bridge.heartbeat())
        lines = [line for line in stderr_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)

        # Programming errors (AttributeError / TypeError) must NOT be swallowed by heartbeat().
        def bad_type(route, data=None, *, timeout=10.0):
            raise TypeError("unexpected signature mismatch")

        bridge.client.call = bad_type
        with self.assertRaises(TypeError):
            bridge.heartbeat()

        def bad_attr(route, data=None, *, timeout=10.0):
            raise AttributeError("broken client attribute")

        bridge.client.call = bad_attr
        with self.assertRaises(AttributeError):
            bridge.heartbeat()

    def test_serve_stdio_stdlib_runs_real_heartbeat_and_rejects_removed_team_tools(self):
        with tempfile.TemporaryDirectory(prefix="v36-mcp-stdio-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state)
            init_actor(state, "antigravity", name="Antigravity", location="Windows", scopes=["demo"])
            agy_token = (state / "tokens" / "antigravity").read_text(encoding="utf-8").strip()

            with Relay(("127.0.0.1", 0), state) as relay:
                srv_thread = threading.Thread(target=relay.serve_forever, daemon=True)
                srv_thread.start()
                base_url = f"http://127.0.0.1:{relay.server_port}"
                try:
                    bridge = RelayMCPBridge(base_url, agy_token, "antigravity")
                    with relay.event_bus.subscribe(actor="owner", is_owner=True) as owner_sub:
                        reqs = [
                            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                            {
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {"name": "team_create", "arguments": {"goal": "x"}},
                            },
                            {
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {"name": "relay_whoami", "arguments": {}},
                            },
                        ]

                        class SlowStream:
                            def __init__(self, payloads):
                                self._lines = [json.dumps(p) + "\n" for p in payloads]

                            def __iter__(self):
                                for line in self._lines:
                                    time.sleep(0.04)
                                    yield line

                        out_buf = io.StringIO()
                        serve_stdio_stdlib(
                            bridge,
                            heartbeat_seconds=0.05,
                            state_dir=state,
                            stdin=SlowStream(reqs),
                            stdout=out_buf,
                        )

                        responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
                        self.assertEqual(len(responses), 3)
                        listed = [t["name"] for t in responses[0]["result"]["tools"]]
                        for removed in REMOVED_TEAM_TOOLS:
                            self.assertNotIn(removed, listed)
                        self.assertIn("relay_whoami", listed)
                        self.assertIn("roundtable_list", listed)
                        # Removed team_create must return JSON-RPC -32602
                        self.assertEqual(responses[1]["error"]["code"], -32602)
                        # Retained relay_whoami succeeds
                        self.assertFalse(responses[2]["result"]["isError"])
                        self.assertEqual(responses[2]["result"]["structuredContent"]["id"], "antigravity")

                        # Heartbeat marked antigravity online and fired presence.seen SSE!
                        self.assertIn("antigravity", relay.seen)
                        events = _drain_events(owner_sub, timeout=0.1)
                        self.assertTrue(
                            any(e["event"] == "presence.seen" and e["data"].get("actor") == "antigravity" for e in events),
                            f"Expected presence.seen for antigravity, got: {events}",
                        )
                finally:
                    relay.shutdown()
                    srv_thread.join(timeout=5)

    def test_serve_stdio_stdlib_heartbeat_thread_does_not_swallow_attribute_or_type_error(self):
        for exc_cls, broken_bridge in (
            (AttributeError, types.SimpleNamespace()),
            (TypeError, types.SimpleNamespace(heartbeat=lambda: (_ for _ in ()).throw(TypeError("bad call")))),
        ):
            with self.subTest(exc_cls=exc_cls.__name__):
                caught_thread_exc = []
                orig_hook = threading.excepthook

                def capture_hook(args):
                    caught_thread_exc.append(args.exc_type)

                class BlockingEmptyStdin:
                    def __iter__(self):
                        time.sleep(0.12)
                        return iter(())

                stderr_buf = io.StringIO()
                out_buf = io.StringIO()
                threading.excepthook = capture_hook
                try:
                    with patch("desk.handoff_mcp.sys.stderr", stderr_buf):
                        serve_stdio_stdlib(
                            broken_bridge,
                            heartbeat_seconds=0.05,
                            stdin=BlockingEmptyStdin(),
                            stdout=out_buf,
                        )
                finally:
                    threading.excepthook = orig_hook

                self.assertIn(exc_cls, caught_thread_exc)
                err_text = stderr_buf.getvalue()
                self.assertIn("heartbeat fatal error", err_text)
                self.assertIn(exc_cls.__name__, err_text)


class TestTask2ServerAuthPresenceAndReloadSSE(unittest.TestCase):
    def test_record_presence_stale_recovery_broadcasts_sse_and_deduplicates_fresh_pings(self):
        with tempfile.TemporaryDirectory(prefix="v36-presence-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state)
            init_actor(state, "antigravity", name="Antigravity", location="Windows", scopes=["demo"])
            with Relay(("127.0.0.1", 0), state) as relay:
                with (
                    relay.event_bus.subscribe(actor="owner", is_owner=True) as owner_sub,
                    relay.event_bus.subscribe(actor="antigravity", is_owner=False) as agent_sub,
                ):
                    # 1. First appearance with publish=False -> was_stale=True -> MUST publish presence.seen!
                    relay.record_presence("antigravity", publish=False)
                    ev1 = owner_sub.get(timeout=0.5)
                    self.assertIsNotNone(ev1)
                    self.assertEqual(ev1["event"], "presence.seen")
                    self.assertEqual(ev1["data"]["actor"], "antigravity")
                    self.assertTrue(ev1["data"].get("online"))
                    self.assertTrue(ev1["data"].get("recovered"))
                    # Fencing: non-owner must not receive owner_only presence.seen
                    self.assertIsNone(agent_sub.get(timeout=0.05))

                    # 2. Immediate follow-up within 45s with publish=False -> NO spam!
                    relay.record_contact("antigravity", publish=False)
                    self.assertIsNone(owner_sub.get(timeout=0.05))

                    # 3. After going stale (>= 45s offline), recovery with publish=False -> MUST publish!
                    with relay._presence_lock:
                        relay.seen["antigravity"] = time.monotonic() - 50.0
                    relay.record_contact("antigravity", publish=False)
                    ev2 = owner_sub.get(timeout=0.5)
                    self.assertIsNotNone(ev2)
                    self.assertEqual(ev2["event"], "presence.seen")
                    self.assertEqual(ev2["data"]["actor"], "antigravity")
                    self.assertTrue(ev2["data"].get("recovered"))

    def test_reload_identities_publishes_members_updated_only_on_real_change_and_hot_reloads(self):
        with tempfile.TemporaryDirectory(prefix="v36-reload-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state, seed_demo=True)
            owner_tok = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()

            with Relay(("127.0.0.1", 0), state) as relay:
                srv_thread = threading.Thread(target=relay.serve_forever, daemon=True)
                srv_thread.start()
                base_url = f"http://127.0.0.1:{relay.server_port}"
                try:
                    with relay.event_bus.subscribe(actor="owner", is_owner=True) as owner_sub:
                        # 1. Identical disk content (only mtime/no-op reload) must NOT emit members.updated.
                        changed_noop = relay.reload_identities()
                        self.assertFalse(changed_noop)
                        self.assertIsNone(owner_sub.get(timeout=0.05))

                        # 2. External addition to identities.json -> reload_identities() emits members.updated!
                        init_actor(state, "antigravity", name="Antigravity", location="Windows", scopes=["demo"])
                        changed_add = relay.reload_identities()
                        self.assertTrue(changed_add)
                        ev_add = owner_sub.get(timeout=0.5)
                        self.assertIsNotNone(ev_add)
                        self.assertEqual(ev_add["event"], "members.updated")
                        self.assertEqual(ev_add["data"]["action"], "identities_reloaded")
                        self.assertIn("antigravity", ev_add["data"]["added"])

                        # 3. External archive via prune_demo_members -> hot reload on next HTTP call emits members.updated!
                        res = admin.prune_demo_members(state, apply=True, names=["frontend"])
                        self.assertEqual(res["archived"], ["frontend"])
                        # Trigger hot reload via authenticated /api/me call (no 30s wait)
                        client = Client(base_url, owner_tok)
                        me = client.call("/api/me")
                        self.assertNotIn("frontend", {m["id"] for m in me["members"]})
                        ev_mod = owner_sub.get(timeout=0.5)
                        self.assertIsNotNone(ev_mod)
                        self.assertEqual(ev_mod["event"], "members.updated")
                        self.assertIn("frontend", ev_mod["data"]["modified"])

                        # 4. Relay.list_identities filters archived by default and supports include_archived=True
                        active_ids = relay.list_identities()
                        self.assertNotIn("frontend", active_ids)
                        self.assertIn("antigravity", active_ids)
                        all_ids = relay.list_identities(include_archived=True)
                        self.assertIn("frontend", all_ids)
                        self.assertTrue(all_ids["frontend"].get("archived"))
                finally:
                    relay.shutdown()
                    srv_thread.join(timeout=5)


class TestTask3DesktopAntigravityAutoDiscovery(unittest.TestCase):
    def _make_fake_cli(self, directory: Path, name: str, version_text: str) -> Path:
        if sys.platform == "win32":
            path = directory / f"{name}.cmd"
            path.write_text(f"@echo off\r\necho {version_text}\r\n", encoding="utf-8")
            return path
        path = directory / name
        path.write_text(f"#!/bin/sh\necho '{version_text}'\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_desktop_app_antigravity_registers_mcp_stdio_without_headless_worker(self):
        with tempfile.TemporaryDirectory(prefix="v36-agy-desk-") as tmp:
            root = Path(tmp)
            state = root / ".relay"
            fake_home = root / "home"
            fake_home.mkdir()
            # Simulate Antigravity Desktop App install with NO `agy` binary on PATH.
            (fake_home / ".gemini" / "antigravity").mkdir(parents=True)

            first = auto_discovery.sync_discovered_agents(
                state,
                REPO_ROOT / "fixtures" / "catalog.json",
                repo_root=root,
                home=fake_home,
                path_env="",
                use_cache=False,
                register_identities=True,
            )
            self.assertTrue(first["ok"])
            self.assertFalse(first["external_configs_modified"])
            self.assertIn("antigravity", first["registered"])
            # Must NEVER spawn headless CLI worker for desktop-app!
            self.assertEqual(first["worker_specs"], [])
            self.assertEqual(first["workers"], [])
            # Must appear in discovered_clis with desktop-app & mcp_stdio & worker_supported=False
            agy_cli = next((c for c in first["discovered_clis"] if c["id"] == "antigravity"), None)
            self.assertIsNotNone(agy_cli)
            self.assertEqual(agy_cli["binary_source"], "desktop-app")
            self.assertEqual(agy_cli["connection_mode"], "mcp_stdio")
            self.assertFalse(agy_cli["worker_supported"])

            # Verify identities.json + token creation + zero fake demo members
            ids = admin.list_identities(state)
            self.assertEqual(set(ids.keys()), {"owner", "antigravity"})
            self.assertEqual(ids["antigravity"]["connection_mode"], "mcp_stdio")
            self.assertEqual(ids["antigravity"]["source"], "auto-discovered")
            self.assertEqual(ids["antigravity"]["adapter"], "antigravity")
            tok_file = state / "tokens" / "antigravity"
            self.assertTrue(tok_file.is_file())
            tok_first = tok_file.read_text(encoding="utf-8")

            # Second run must be 100% idempotent (no re-registration, no token rotation, still no worker).
            second = auto_discovery.sync_discovered_agents(
                state,
                REPO_ROOT / "fixtures" / "catalog.json",
                repo_root=root,
                home=fake_home,
                path_env="",
                use_cache=False,
                register_identities=True,
            )
            self.assertEqual(second["registered"], [])
            self.assertEqual(second["existing"], ["antigravity"])
            self.assertEqual(second["worker_specs"], [])
            self.assertEqual(second["workers"], [])
            self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_first)

    def test_mixed_desktop_antigravity_and_cli_claude_separates_mcp_stdio_from_headless_worker(self):
        with tempfile.TemporaryDirectory(prefix="v36-agy-mixed-") as tmp:
            root = Path(tmp)
            state = root / ".relay"
            fake_home = root / "home"
            fake_bin = root / "bin"
            fake_home.mkdir()
            fake_bin.mkdir()
            (fake_home / ".gemini" / "antigravity").mkdir(parents=True)
            self._make_fake_cli(fake_bin, "claude", "claude 1.9.0")

            res = auto_discovery.sync_discovered_agents(
                state,
                REPO_ROOT / "fixtures" / "catalog.json",
                repo_root=root,
                home=fake_home,
                path_env=str(fake_bin),
                use_cache=False,
                register_identities=True,
            )
            self.assertEqual(set(res["registered"]), {"antigravity", "claude"})
            # Only claude gets a headless worker; antigravity desktop-app does NOT.
            self.assertEqual(res["worker_specs"], [("claude", "claude")])
            self.assertEqual([w["actor"] for w in res["workers"]], ["claude"])
            ids = admin.list_identities(state)
            self.assertEqual(ids["antigravity"]["connection_mode"], "mcp_stdio")
            self.assertEqual(ids["claude"]["connection_mode"], "cli_worker")

    def test_uninstalled_agent_is_not_registered(self):
        with tempfile.TemporaryDirectory(prefix="v36-agy-none-") as tmp:
            root = Path(tmp)
            state = root / ".relay"
            fake_home = root / "home"
            fake_home.mkdir()
            res = auto_discovery.sync_discovered_agents(
                state,
                repo_root=root,
                home=fake_home,
                path_env="",
                use_cache=False,
                register_identities=True,
            )
            self.assertEqual(res["registered"], [])
            self.assertEqual(res["discovered_clis"], [])
            self.assertEqual(set(admin.list_identities(state).keys()), {"owner"})


class TestTask4AdminInitAndPruneDemo(unittest.TestCase):
    def test_init_defaults_to_owner_only_and_supports_seed_demo_and_saber(self):
        with tempfile.TemporaryDirectory(prefix="v36-admin-init-") as tmp:
            root = Path(tmp)

            # 1. Default init() creates ONLY owner (no backend/expert/frontend/guest).
            clean_state = root / "clean"
            admin.init(clean_state)
            clean_ids = admin.list_identities(clean_state)
            self.assertEqual(set(clean_ids.keys()), {"owner"})
            self.assertTrue(clean_ids["owner"]["is_owner"])
            self.assertTrue((clean_state / "tokens" / "owner").is_file())
            for fake in ("backend", "expert", "frontend", "guest"):
                self.assertFalse((clean_state / "tokens" / fake).exists())

            # 2. init(..., include_saber=True) creates owner + saber (still zero demo ghosts).
            saber_state = root / "with-saber"
            admin.init(saber_state, include_saber=True)
            saber_ids = admin.list_identities(saber_state)
            self.assertEqual(set(saber_ids.keys()), {"owner", "saber"})
            self.assertTrue(saber_ids["saber"]["coordinator"])

            # 3. init(..., seed_demo=True) explicitly creates legacy demo fixtures.
            demo_state = root / "demo"
            admin.init(demo_state, seed_demo=True)
            demo_ids = admin.list_identities(demo_state)
            self.assertEqual(set(demo_ids.keys()), {"owner", "backend", "expert", "frontend", "guest"})

            # 4. CLI `init --seed-demo` works and `init` without flag stays clean.
            cli_clean = root / "cli-clean"
            proc1 = subprocess.run(
                [sys.executable, "-m", "desk.admin", "init", "--state", str(cli_clean)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(set(admin.list_identities(cli_clean).keys()), {"owner"})
            # Ensure CLI output never prints plaintext token
            owner_tok = (cli_clean / "tokens" / "owner").read_text(encoding="utf-8").strip()
            self.assertNotIn(owner_tok, proc1.stdout)

            cli_demo = root / "cli-demo"
            subprocess.run(
                [sys.executable, "-m", "desk.admin", "init", "--state", str(cli_demo), "--seed-demo"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(set(admin.list_identities(cli_demo).keys()), {"owner", "backend", "expert", "frontend", "guest"})

    def test_prune_demo_dry_run_apply_protections_and_sqlite_history_preservation(self):
        with tempfile.TemporaryDirectory(prefix="v36-prune-demo-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state, seed_demo=True)
            admin.ensure_saber_identity(state)
            init_actor(state, "muse", name="Muse Code", location="Windows", scopes=["demo"])
            init_actor(state, "antigravity", name="Antigravity", location="Windows", scopes=["demo"])
            # Mark expert as auto-discovered (real installed source) so prune-demo must skip it!
            id_path = state / "identities.json"
            raw_ids = json.loads(id_path.read_text(encoding="utf-8"))
            raw_ids["expert"]["source"] = "auto-discovered"
            raw_ids["expert"]["adapter"] = "hermes"
            # Add a real external paired member that must also never be touched
            raw_ids["paired-ext"] = {
                "name": "外部配对设备",
                "location": "LAN",
                "role": "agent",
                "scopes": ["demo"],
                "pairing_status": "paired",
            }
            id_path.write_text(json.dumps(raw_ids, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            # Seed SQLite history authored by backend and frontend BEFORE pruning.
            store = Store(state / "central.sqlite", raw_ids)
            tid = store.handle("owner", "POST", "/api/threads", {"key": "p0-hist-t", "scope": "demo", "title": "历史会话"})["id"]
            store.handle("backend", "POST", f"/api/threads/{tid}/messages", {"key": "p0-hist-m1", "text": "后端历史交付记录"})
            store.handle("frontend", "POST", f"/api/threads/{tid}/messages", {"key": "p0-hist-m2", "text": "前端历史交付记录"})

            # 1. CLI dry-run (default, no --apply) reports candidates without modifying disk!
            before_text = id_path.read_text(encoding="utf-8")
            dry_proc = subprocess.run(
                [sys.executable, "-m", "desk.admin", "prune-demo", "--state", str(state)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            dry_res = json.loads(dry_proc.stdout)
            self.assertTrue(dry_res["dry_run"])
            self.assertFalse(dry_res["applied"])
            self.assertEqual(set(dry_res["candidates"]), {"backend", "frontend", "guest"})
            self.assertEqual(dry_res["archived"], [])
            # expert skipped due to installed_source
            self.assertTrue(any(s["actor"] == "expert" and s["reason"] == "installed_source" for s in dry_res["skipped"]))
            self.assertEqual(id_path.read_text(encoding="utf-8"), before_text)

            # 2. Explicit name filter trying to target protected actors + frontend:
            #    protected actors MUST be skipped; only frontend archived!
            filt_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "desk.admin",
                    "prune-demo",
                    "--state",
                    str(state),
                    "--filter",
                    "owner,saber,muse,antigravity,paired-ext,frontend",
                    "--apply",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            filt_res = json.loads(filt_proc.stdout)
            self.assertFalse(filt_res["dry_run"])
            self.assertTrue(filt_res["applied"])
            self.assertEqual(filt_res["archived"], ["frontend"])
            skipped_map = {s["actor"]: s["reason"] for s in filt_res["skipped"]}
            for protected in ("owner", "saber", "muse", "antigravity"):
                self.assertEqual(skipped_map.get(protected), "protected")
            self.assertEqual(skipped_map.get("paired-ext"), "active_external_connection")

            # 3. Full --apply prunes remaining demo ghosts (backend, guest) and skips already-archived frontend.
            apply_proc = subprocess.run(
                [sys.executable, "-m", "desk.admin", "prune-demo", "--state", str(state), "--apply"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            apply_res = json.loads(apply_proc.stdout)
            self.assertTrue(apply_res["applied"])
            self.assertEqual(set(apply_res["archived"]), {"backend", "guest"})

            # 4. list_identities filters archived by default, and includes them with include_archived=True.
            active_ids = admin.list_identities(state)
            self.assertNotIn("backend", active_ids)
            self.assertNotIn("frontend", active_ids)
            self.assertNotIn("guest", active_ids)
            for kept in ("owner", "saber", "muse", "antigravity", "expert", "paired-ext"):
                self.assertIn(kept, active_ids)

            all_ids = admin.list_identities(state, include_archived=True)
            for pruned in ("backend", "frontend", "guest"):
                self.assertTrue(all_ids[pruned]["archived"])
                self.assertEqual(all_ids[pruned]["archived_reason"], "pruned_demo")

            # 5. Live Relay verifies archived demo members are hidden from /api/me,
            #    cannot authenticate, AND historical SQLite thread messages remain 100% readable!
            owner_tok = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()
            backend_tok = (state / "tokens" / "backend").read_text(encoding="utf-8").strip()
            with Relay(("127.0.0.1", 0), state) as relay:
                srv_thread = threading.Thread(target=relay.serve_forever, daemon=True)
                srv_thread.start()
                base_url = f"http://127.0.0.1:{relay.server_port}"
                try:
                    owner_client = Client(base_url, owner_tok)
                    me = owner_client.call("/api/me")
                    visible_ids = {m["id"] for m in me["members"]}
                    self.assertNotIn("backend", visible_ids)
                    self.assertNotIn("frontend", visible_ids)
                    self.assertNotIn("guest", visible_ids)
                    self.assertIn("saber", visible_ids)
                    self.assertIn("antigravity", visible_ids)
                    self.assertIn("muse", visible_ids)

                    # Archived backend token rejected with 401
                    with self.assertRaises(RemoteError) as ctx:
                        Client(base_url, backend_tok).call("/api/me")
                    self.assertEqual(ctx.exception.status, 401)

                    # Historical posts authored by archived backend/frontend are 100% intact & readable!
                    thread_view = owner_client.call(f"/api/threads/{tid}")
                    texts = {(m["actor"], m["text"]) for m in thread_view["messages"]}
                    self.assertIn(("backend", "后端历史交付记录"), texts)
                    self.assertIn(("frontend", "前端历史交付记录"), texts)
                finally:
                    relay.shutdown()
                    srv_thread.join(timeout=5)

    def test_prune_demo_protects_actor_with_active_sqlite_task_lease(self):
        with tempfile.TemporaryDirectory(prefix="v36-prune-lease-") as tmp:
            state = Path(tmp) / ".relay"
            admin.init(state, seed_demo=True)
            ids = admin.list_identities(state)
            store = Store(state / "central.sqlite", ids)
            tid = store.handle("owner", "POST", "/api/threads", {"key": "lease-t", "scope": "demo", "title": "活跃租约"})["id"]
            task = store.handle(
                "owner",
                "POST",
                f"/api/threads/{tid}/tasks",
                {
                    "key": "lease-task-1",
                    "target": "backend",
                    "action": "inspect",
                    "version": "v1",
                    "goal": "检查",
                    "hint": "relay-sample",
                    "acceptance": "返回结果",
                },
            )
            # Simulate active running lease for backend in SQLite
            with closing(sqlite3.connect(str(state / "central.sqlite"))) as conn, conn:
                conn.execute(
                    "UPDATE tasks SET status='running', lease='live-lease', lease_end=? WHERE id=?",
                    (time.time() + 300.0, task["id"]),
                )

            res = admin.prune_demo_members(state, apply=True)
            self.assertNotIn("backend", res["archived"])
            self.assertIn("frontend", res["archived"])
            self.assertIn("guest", res["archived"])
            self.assertTrue(
                any(s["actor"] == "backend" and s["reason"] == "active_external_connection" for s in res["skipped"])
            )


if __name__ == "__main__":
    unittest.main()
