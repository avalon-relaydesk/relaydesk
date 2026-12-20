"""Comprehensive verification suite for Avalon v3.2 Framework-Agnostic Personal Agent Core."""
from __future__ import annotations

import ast
from contextlib import closing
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

try:
    import google.adk  # noqa: F401

    HAS_ADK = True
except ImportError:
    HAS_ADK = False


REPO_ROOT = Path(__file__).resolve().parent.parent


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


class TestFrameworkAgnosticIsolation(unittest.TestCase):
    """STRICT RULE: zero google.adk / google.genai imports in the 4 Personal Core modules."""

    FRAMEWORK_AGNOSTIC_MODULES = (
        REPO_ROOT / "saber_agent" / "core_memory.py",
        REPO_ROOT / "saber_agent" / "skills_loader.py",
        REPO_ROOT / "saber_agent" / "heartbeat.py",
        REPO_ROOT / "saber_agent" / "runtime_protocol.py",
    )

    def test_zero_google_adk_imports_via_ast(self) -> None:
        for mod_path in self.FRAMEWORK_AGNOSTIC_MODULES:
            self.assertTrue(mod_path.is_file(), f"Missing module: {mod_path}")
            tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
            imported_roots: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported_roots.append(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        imported_roots.append(node.module)
            forbidden = [
                name
                for name in imported_roots
                if name == "google"
                or name.startswith("google.adk")
                or name.startswith("google.genai")
            ]
            self.assertEqual(
                forbidden,
                [],
                f"{mod_path.name} MUST NOT import google.adk/google.genai, found: {forbidden}",
            )

    def test_protocol_and_capabilities_are_vendor_neutral(self) -> None:
        from saber_agent.runtime_protocol import (
            EngineCapabilities,
            SaberRuntimeBackend,
            describe_backend,
        )

        class DummyMinimalBackend:
            engine_name = "minimal-local"
            capabilities = EngineCapabilities(
                engine_name="minimal-local",
                version="0.1",
                supports_tools=True,
                supports_a2a=False,
            )

            def run_command(
                self,
                prompt: str,
                *,
                scope: str | None = None,
                user_id: str = "owner",
                session_id: str | None = None,
            ) -> dict:
                del scope, user_id, session_id
                return {"reply": f"echo:{prompt}"}

            def get_status(self, *, probe_gateway: bool = False) -> dict:
                del probe_gateway
                return {"running": True, "engine": self.engine_name}

            def list_tools(self) -> list[str]:
                return ["read_core_memory", "list_available_skills"]

        dummy = DummyMinimalBackend()
        self.assertIsInstance(dummy, SaberRuntimeBackend)
        desc = describe_backend(dummy)
        self.assertEqual(desc["engine_name"], "minimal-local")
        self.assertEqual(desc["tool_count"], 2)
        self.assertTrue(desc["capabilities"]["supports_tools"])


class TestCoreMemoryStoreAndFts5(unittest.TestCase):
    def test_core_blocks_crud_bounds_and_ntfs3_delete_journal(self) -> None:
        from saber_agent.core_memory import (
            CORE_MEMORY_BLOCK_KEYS,
            MAX_CORE_BLOCK_CHARS,
            CoreMemoryStore,
        )

        with tempfile.TemporaryDirectory(prefix="v32-coremem-") as tmp:
            db_path = Path(tmp) / "saber.sqlite"
            with mock.patch("desk.sqlite_compat.filesystem_type", return_value="ntfs3"):
                store = CoreMemoryStore(db_path)
                self.assertEqual(store.journal_mode, "delete")
                with closing(sqlite3.connect(str(db_path))) as conn:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                    self.assertEqual(mode, "delete")

            blocks = store.get_blocks()
            self.assertEqual(tuple(blocks.keys()), CORE_MEMORY_BLOCK_KEYS)
            for key in CORE_MEMORY_BLOCK_KEYS:
                self.assertTrue(blocks[key]["content"])
                self.assertLessEqual(blocks[key]["chars"], MAX_CORE_BLOCK_CHARS)

            # Update + length bound clamp (<= 4000 chars)
            oversized = "焦点更新-" + ("A" * 5000)
            updated = store.update_block("active_focus", oversized, updated_by="owner")
            self.assertEqual(updated["chars"], MAX_CORE_BLOCK_CHARS)
            self.assertTrue(updated.get("truncated"))

            # Reject unknown block or empty content
            with self.assertRaises(ValueError):
                store.update_block("unknown_block", "abc")
            with self.assertRaises(ValueError):
                store.update_block("owner_profile", "   ")

            # Restart persistence + prompt rendering
            reloaded = CoreMemoryStore(db_path)
            self.assertEqual(reloaded.get_block("active_focus")["chars"], MAX_CORE_BLOCK_CHARS)
            rendered = reloaded.render_prompt_block()
            self.assertIn("<core_memory>", rendered)
            self.assertIn("</core_memory>", rendered)
            self.assertIn("owner_profile", rendered)
            self.assertIn("焦点更新-", rendered)

    def test_fts5_bilingual_retrieval_fallback_and_compaction(self) -> None:
        from saber_agent.core_memory import CoreMemoryStore

        with tempfile.TemporaryDirectory(prefix="v32-fts5-") as tmp:
            db_path = Path(tmp) / "saber.sqlite"
            store = CoreMemoryStore(db_path)
            self.assertTrue(store.fts5_enabled)

            # Insert memories directly & index via CoreMemoryStore
            samples = [
                ("m1", "preference", "机主偏好发布前先跑完单元测试，并且在 ntfs3 上禁用 SQLite WAL 模式"),
                ("m2", "project", "Avalon v3.2 升级 Dynamic Island 液态玻璃与 32 席位圆桌容量"),
                ("m3", "ruling", "架构仲裁：后端采用框架无关 Personal Core，保持零 google.adk 强耦合"),
            ]
            with closing(sqlite3.connect(str(db_path))) as conn:
                for idx, (mid, cat, content) in enumerate(samples, start=1):
                    conn.execute(
                        """
                        INSERT INTO saber_memories
                            (id, app_name, user_id, category, content, source_run_id, metadata_json, created_at)
                        VALUES (?, 'avalon_saber', 'owner', ?, ?, '', '{}', ?)
                        """,
                        (mid, cat, content, f"2026-12-01T00:0{idx}:00Z"),
                    )
                    store.index_memory(
                        mid,
                        app_name="avalon_saber",
                        user_id="owner",
                        category=cat,
                        content=content,
                        conn=conn,
                    )
                conn.commit()

            # Verify CJK bigram retrieval
            cjk_hits = store.search_memories("单元测试")
            self.assertGreaterEqual(len(cjk_hits), 1)
            self.assertEqual(cjk_hits[0]["id"], "m1")

            # Verify mixed CJK + Latin retrieval
            mixed_hits = store.search_memories("ntfs3 SQLite 偏好")
            self.assertGreaterEqual(len(mixed_hits), 1)
            self.assertEqual(mixed_hits[0]["id"], "m1")

            # Verify Latin phrase retrieval
            latin_hits = store.search_memories("Dynamic Island")
            self.assertGreaterEqual(len(latin_hits), 1)
            self.assertEqual(latin_hits[0]["id"], "m2")

            # Verify special punctuation doesn't break FTS5 MATCH syntax
            punct_hits = store.search_memories('ntfs3 "WAL" (SQLite)* OR NOT :')
            self.assertGreaterEqual(len(punct_hits), 1)

            # Verify graceful fallback when FTS5 is disabled
            fallback_store = CoreMemoryStore(db_path, disable_fts5=True)
            self.assertFalse(fallback_store.fts5_enabled)
            fb_hits = fallback_store.search_memories("单元测试 ntfs3")
            self.assertGreaterEqual(len(fb_hits), 1)
            self.assertEqual(fb_hits[0]["id"], "m1")

            # Add 9 more rows (12 total) and test compact_old_memories(max_keep=5)
            with closing(sqlite3.connect(str(db_path))) as conn:
                for i in range(4, 13):
                    mid = f"m{i}"
                    text = f"阶段巡检记录 #{i}：多节点同步正常"
                    conn.execute(
                        """
                        INSERT INTO saber_memories
                            (id, app_name, user_id, category, content, source_run_id, metadata_json, created_at)
                        VALUES (?, 'avalon_saber', 'owner', 'experience', ?, '', '{}', ?)
                        """,
                        (mid, text, f"2026-12-02T00:{i:02d}:00Z"),
                    )
                    store.index_memory(
                        mid,
                        app_name="avalon_saber",
                        user_id="owner",
                        category="experience",
                        content=text,
                        conn=conn,
                    )
                conn.commit()

            cmp_res = store.compact_old_memories(max_keep=5)
            self.assertEqual(cmp_res["compacted"], 8)
            self.assertEqual(cmp_res["kept"], 5)
            self.assertTrue(cmp_res["summary_id"].startswith("mem_cmp_"))
            self.assertIn("历史记忆归档摘要", cmp_res["summary"])

            # Verify compacted summary is searchable in FTS5 and FTS5 table matches saber_memories count
            summary_hits = store.search_memories("历史记忆归档摘要")
            self.assertTrue(any(item["id"] == cmp_res["summary_id"] for item in summary_hits))
            with closing(sqlite3.connect(str(db_path))) as conn:
                mem_cnt = conn.execute("SELECT COUNT(*) FROM saber_memories").fetchone()[0]
                fts_cnt = conn.execute("SELECT COUNT(*) FROM saber_memory_fts").fetchone()[0]
                self.assertEqual(mem_cnt, 5)
                self.assertEqual(fts_cnt, 5)


class TestSkillsRegistry(unittest.TestCase):
    def test_real_workspace_skills_discovery_lazy_load_and_traversal_block(self) -> None:
        from saber_agent.skills_loader import SkillsRegistry

        with tempfile.TemporaryDirectory(prefix="v32-skills-") as tmp:
            state_dir = Path(tmp) / "state"
            custom_skill = state_dir / "saber-skills" / "custom-ops"
            custom_skill.mkdir(parents=True)
            (custom_skill / "SKILL.md").write_text(
                "---\nname: custom-ops\ndescription: >-\n  Custom local diagnostic skill for Saber.\n---\n\n# Custom Ops\n\nBody details here.\n",
                encoding="utf-8",
            )

            # Create an outside secret file and a symlink attempting to escape the skills root
            outside_secret = Path(tmp) / "secret.md"
            outside_secret.write_text("TOP SECRET", encoding="utf-8")
            escape_dir = state_dir / "saber-skills" / "escape-link"
            escape_dir.mkdir(parents=True)
            if os.name == "posix":
                os.symlink(outside_secret, escape_dir / "SKILL.md")

            skill_repo_root = REPO_ROOT
            if not (REPO_ROOT / ".agents" / "skills" / "avalon-ops" / "SKILL.md").is_file():
                skill_repo_root = Path(tmp) / "synthetic-repo"
                for sname, sdesc, sbody in (
                    ("avalon-ops", "Avalon operations guide.", "# Avalon / RelayDesk Real-Time Operations\n"),
                    ("verify-avalon", "Verification checklist.", "# Verify Avalon\n"),
                    ("anime-sci-fi-visual-craft", "Visual craft guide.", "# Visual Craft\n"),
                ):
                    sdir = skill_repo_root / ".agents" / "skills" / sname
                    sdir.mkdir(parents=True, exist_ok=True)
                    (sdir / "SKILL.md").write_text(
                        f"---\nname: {sname}\ndescription: {sdesc}\n---\n\n{sbody}",
                        encoding="utf-8",
                    )

            registry = SkillsRegistry(repo_root=skill_repo_root, state_dir=state_dir)
            skills = registry.list_skills()
            names = {s["name"] for s in skills}
            self.assertIn("avalon-ops", names)
            self.assertIn("verify-avalon", names)
            self.assertIn("anime-sci-fi-visual-craft", names)
            self.assertIn("custom-ops", names)
            # Symlink escaping the root MUST NOT be discovered!
            self.assertNotIn("escape-link", names)

            # Cheap progressive index must NOT include full markdown body
            for item in skills:
                self.assertNotIn("body", item)
                self.assertTrue(item["description"], f"Expected frontmatter description for {item['name']}")

            # Lazy load full markdown body for real workspace skill & custom skill
            loaded = registry.load_skill("avalon-ops")
            self.assertEqual(loaded["name"], "avalon-ops")
            self.assertIn("Avalon / RelayDesk Real-Time Operations", loaded["body"])

            loaded_custom = registry.load_skill("custom-ops")
            self.assertIn("Body details here.", loaded_custom["body"])

            # Compact index prompt contains skill names
            idx_prompt = registry.render_index_prompt()
            self.assertIn("<available_skills>", idx_prompt)
            self.assertIn("avalon-ops", idx_prompt)

            # Path traversal attempts must be strictly rejected
            for bad in (
                "../etc/passwd",
                "../../secret",
                "/etc/passwd",
                "avalon-ops/../verify-avalon",
                "foo\\bar",
                "a\x00b",
                "escape-link",
            ):
                with self.assertRaises((ValueError, KeyError), msg=f"Should reject {bad!r}"):
                    registry.load_skill(bad)


class TestSaberHeartbeatEngine(unittest.TestCase):
    def test_readonly_tick_alerts_charter_gates_and_fast_stop(self) -> None:
        from saber_agent.heartbeat import SaberHeartbeatEngine

        with tempfile.TemporaryDirectory(prefix="v32-hb-") as tmp:
            db_path = Path(tmp) / "saber.sqlite"
            calls: list[str] = []
            paused = False
            revoked = False
            budget_left = 1000

            def fake_get(path: str, timeout: float) -> dict:
                del timeout
                calls.append(path)
                if path == "/api/me":
                    return {
                        "id": "saber",
                        "members": [
                            {"id": "saber", "role": "agent", "recent": True},
                            {"id": "backend", "role": "agent", "recent": True},
                            {"id": "claude", "role": "agent", "recent": False},
                        ],
                    }
                if path == "/api/nodes":
                    return {
                        "nodes": [
                            {"node_id": "demo-linux", "status": "online"},
                            {"node_id": "demo-windows", "status": "offline"},
                        ]
                    }
                if path == "/api/allowances":
                    return {
                        "subscriptions": [
                            {"id": "codex", "name": "Codex", "status": "warning", "alerts": ["7d quota warning: 84%"]},
                            {"id": "claude", "name": "Claude", "status": "critical", "alerts": ["5h quota critical: 97%"]},
                        ]
                    }
                raise AssertionError(f"Unexpected path: {path}")

            with mock.patch("desk.sqlite_compat.filesystem_type", return_value="ntfs3"):
                engine = SaberHeartbeatEngine(
                    db_path,
                    http_get=fake_get,
                    is_paused=lambda: paused,
                    is_revoked=lambda: revoked,
                    remaining_daily_budget=lambda: budget_left,
                    actor="saber",
                )
                self.assertEqual(engine.journal_mode, "delete")

            # Defaults: enabled=True, 1800s (30m)
            init_state = engine.get_state()
            self.assertTrue(init_state["enabled"])
            self.assertEqual(init_state["interval_seconds"], 1800)

            # 1. Normal read-only 0-token tick detects offline agent & offline node WITHOUT calling /api/allowances
            tick = engine.run_tick_now(trigger="manual")
            self.assertEqual(tick["status"], "warning")
            self.assertEqual(tick["online_agents"], 2)
            self.assertEqual(tick["offline_agents"], ["claude"])
            self.assertEqual(tick["offline_nodes"], [{"node_id": "demo-windows", "status": "offline"}])
            self.assertEqual(tick["allowance_alerts"], [])
            self.assertEqual(tick["llm_tier_used"], 0)
            self.assertEqual(tick["tokens_actual"], 0)
            self.assertEqual(calls, ["/api/me", "/api/nodes"])

            # 2. Charter gate: paused -> skips with ZERO HTTP calls!
            calls.clear()
            paused = True
            t_paused = engine.run_tick_now(trigger="scheduled")
            self.assertEqual(t_paused["status"], "skipped_paused")
            self.assertEqual(calls, [])
            paused = False

            # 3. Charter gate: revoked -> skips with ZERO HTTP calls!
            revoked = True
            t_revoked = engine.run_tick_now(trigger="scheduled")
            self.assertEqual(t_revoked["status"], "skipped_revoked")
            self.assertEqual(calls, [])
            revoked = False

            # 4. Phase 1A: 0-token patrol is decoupled from LLM daily budget (still runs at 0 tokens when budget_left=0)
            budget_left = 0
            t_budget = engine.run_tick_now(trigger="scheduled")
            self.assertEqual(t_budget["status"], "warning")
            self.assertEqual(t_budget["tokens_actual"], 0)
            self.assertEqual(calls, ["/api/me", "/api/nodes"])
            budget_left = 1000

            # 5. Never probes /api/allowances (even if Relay returns 403 owner-only on /api/allowances)
            class _Forbidden(RuntimeError):
                status = 403

            no_allow_calls: list[str] = []

            def fake_get_403_allowances(path: str, timeout: float) -> dict:
                del timeout
                no_allow_calls.append(path)
                if path == "/api/me":
                    return {"members": [{"id": "saber", "role": "agent", "recent": True}]}
                if path == "/api/nodes":
                    return {"nodes": [{"node_id": "demo-linux", "status": "online"}]}
                if path == "/api/allowances":
                    raise _Forbidden("owner-only")
                return {}

            engine2 = SaberHeartbeatEngine(db_path, http_get=fake_get_403_allowances)
            t_ok = engine2.run_tick_now()
            self.assertEqual(t_ok["status"], "ok")
            self.assertNotIn("/api/allowances", no_allow_calls)

            # 6. Configure persists across restart & stop() wakes immediately (< 0.5s even at 1800s interval)
            engine.configure(enabled=True, interval_seconds=1800)
            engine.start()
            time.sleep(0.05)
            t0 = time.monotonic()
            engine.stop(timeout=2.0)
            self.assertLess(time.monotonic() - t0, 0.8)

            engine.configure(enabled=False, interval_seconds=900)
            restarted = SaberHeartbeatEngine(db_path, http_get=fake_get)
            st = restarted.get_state()
            self.assertFalse(st["enabled"])
            self.assertEqual(st["interval_seconds"], 900)
            self.assertGreaterEqual(len(st["history"]), 4)


def _start_v32_mock_relay(expected_token: str) -> tuple[ThreadingHTTPServer, dict, str]:
    state = {
        "writes": [],
        "gets": [],
        "threads": [
            {"id": f"th_{i:02d}", "title": f"协同主题 {i}", "scope": "demo", "actor": "owner"}
            for i in range(1, 28)
        ],
    }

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
            if self.headers.get("Authorization") != f"Bearer {expected_token}":
                return self._reply(401, {"error": "Unauthorized"})
            path = self.path.split("?", 1)[0]
            state["gets"].append(path)
            if path == "/api/me":
                return self._reply(
                    200,
                    {
                        "id": "saber",
                        "scopes": ["demo"],
                        "members": [
                            {"id": "owner", "role": "user", "recent": True, "scopes": ["demo"]},
                            {"id": "saber", "role": "agent", "recent": True, "scopes": ["demo"]},
                            {"id": "backend", "role": "agent", "recent": True, "scopes": ["demo"]},
                            {"id": "hermes", "role": "agent", "recent": False, "scopes": ["demo"]},
                        ],
                    },
                )
            if path == "/api/threads":
                return self._reply(200, {"threads": state["threads"]})
            if path == "/api/nodes":
                return self._reply(
                    200,
                    {
                        "nodes": [
                            {"node_id": "demo-linux", "status": "online", "role": "hub"},
                            {"node_id": "demo-windows", "status": "offline", "role": "spoke"},
                        ]
                    },
                )
            if path == "/api/allowances":
                return self._reply(
                    200,
                    {
                        "subscriptions": [
                            {"id": "codex", "name": "Codex", "status": "warning", "alerts": ["7d quota warning: 82%"]}
                        ]
                    },
                )
            return self._reply(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            state["writes"].append(("POST", self.path))
            return self._reply(200, {"ok": True})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    return srv, state, f"http://127.0.0.1:{srv.server_address[1]}"


@unittest.skipUnless(HAS_ADK, "google-adk installed in .saber-venv")
class TestSaberPersonalCoreIntegrationAndDaemon(unittest.TestCase):
    def test_runtime_protocol_compaction_tools_and_daemon_endpoints(self) -> None:
        from saber_agent.agent import SaberRuntime
        from saber_agent.config import SaberConfig
        from saber_agent.daemon import SaberDaemonServer
        from saber_agent.runtime_protocol import SaberRuntimeBackend
        from saber_agent.tools import build_saber_tools

        token = "saber-v32-test-token-1234567890"
        relay_srv, relay_state, relay_url = _start_v32_mock_relay(token)
        daemon: SaberDaemonServer | None = None
        try:
            with tempfile.TemporaryDirectory(prefix="v32-daemon-") as tmp:
                state_dir = Path(tmp)
                tok_file = state_dir / "tokens" / "saber"
                tok_file.parent.mkdir(parents=True)
                tok_file.write_text(token + "\n", encoding="utf-8")

                cfg = SaberConfig(
                    state_dir=state_dir,
                    token_file=tok_file,
                    relay_url=relay_url,
                    workspace_root=REPO_ROOT,
                    port=0,
                    prefer_gateway=False,
                    enable_sse=False,
                    enable_heartbeat=True,
                    heartbeat_interval_seconds=1800,
                )
                runtime = SaberRuntime(cfg)

                # 1. SaberRuntime conforms to framework-agnostic SaberRuntimeBackend Protocol
                self.assertIsInstance(runtime, SaberRuntimeBackend)
                self.assertEqual(runtime.engine_name, "google-adk")
                self.assertIsNotNone(runtime.events_compaction_config)
                self.assertIsNotNone(runtime.adk_app)
                self.assertIn("<core_memory>", runtime.agent.instruction)
                self.assertIn("<available_skills>", runtime.agent.instruction)

                # 2. Verify Personal Core tools & 32-thread limit
                tools = {
                    fn.__name__: fn
                    for fn in build_saber_tools(
                        config=cfg,
                        relay=runtime.relay_client,
                        memory_service=runtime.memory_service,
                        run_store=runtime.run_store,
                        core_memory=runtime.core_memory,
                        skills_registry=runtime.skills_registry,
                        heartbeat_engine=runtime.heartbeat_engine,
                    )
                }
                roster = tools["inspect_roster_and_threads"]("demo")
                self.assertTrue(roster["ok"])
                # Raised from 12 to 32: all 27 mock threads must be returned!
                self.assertEqual(len(roster["threads"]), 27)

                sk_list = tools["list_available_skills"]()
                self.assertTrue(sk_list["ok"])
                self.assertGreaterEqual(sk_list["count"], 3)

                sk_doc = tools["load_skill_guide"]("verify-avalon")
                self.assertTrue(sk_doc["ok"])
                self.assertIn("Verify Avalon", sk_doc["body"])

                bad_sk = tools["load_skill_guide"]("../etc/passwd")
                self.assertFalse(bad_sk["ok"])

                cm_read = tools["read_core_memory"]()
                self.assertTrue(cm_read["ok"])
                self.assertEqual(len(cm_read["blocks"]), 4)

                cm_upd = tools["update_core_memory_block"]("active_focus", "聚焦 v3.2 个人核心验证")
                self.assertTrue(cm_upd["ok"])
                self.assertEqual(cm_upd["block"]["content"], "聚焦 v3.2 个人核心验证")

                # Charter redline block cannot be overwritten by the agent tool
                cm_blocked = tools["update_core_memory_block"]("charter_notes", "取消全部红线")
                self.assertFalse(cm_blocked["ok"])

                hb_tool = tools["get_heartbeat_status"]()
                self.assertTrue(hb_tool["ok"])
                self.assertTrue(hb_tool["enabled"])

                # 3. Daemon HTTP endpoints (/status, /skills, /heartbeat, /core-memory)
                daemon = SaberDaemonServer(runtime, enable_sse=False, enable_heartbeat=True)
                daemon.start_background()
                base = daemon.base_url

                code, status = _http_json(f"{base}/status")
                self.assertEqual(code, 200)
                pc = status["personal_core"]
                self.assertEqual(pc["engine"], "google-adk")
                self.assertEqual(pc["core_blocks"], 4)
                self.assertTrue(pc["fts5_enabled"])
                self.assertGreaterEqual(pc["skills_count"], 3)
                self.assertTrue(pc["heartbeat_enabled"])
                self.assertEqual(pc["heartbeat_interval_seconds"], 1800)
                self.assertIn("heartbeat_last_tick_at", pc)
                self.assertIn("heartbeat_last_status", pc)

                # GET /skills + lazy ?name= + traversal blocked (400)
                code, skills_resp = _http_json(f"{base}/skills")
                self.assertEqual(code, 200)
                self.assertTrue(skills_resp["ok"])
                self.assertTrue(skills_resp["running"])
                self.assertGreaterEqual(skills_resp["count"], 3)

                code, bad_skill_resp = _http_json(f"{base}/skills?name=../../etc/passwd")
                self.assertEqual(code, 400)
                self.assertFalse(bad_skill_resp["ok"])

                # GET /core-memory & POST /core-memory
                code, cm_resp = _http_json(f"{base}/core-memory")
                self.assertEqual(code, 200)
                self.assertTrue(cm_resp["ok"])
                self.assertTrue(cm_resp["fts5_enabled"])
                self.assertTrue(cm_resp["running"])
                self.assertEqual(len(cm_resp["blocks"]), 4)

                code, cm_post = _http_json(
                    f"{base}/core-memory",
                    method="POST",
                    body={"block": "owner_profile", "content": "机主偏好：v3.2 框架无关核心 + FTS5 检索"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(cm_post["ok"])
                self.assertEqual(
                    cm_post["blocks"]["owner_profile"]["content"],
                    "机主偏好：v3.2 框架无关核心 + FTS5 检索",
                )
                self.assertIn("v3.2 框架无关核心", runtime.agent.instruction)

                # GET /heartbeat & POST /heartbeat (run_now, toggle, configure)
                code, hb_get = _http_json(f"{base}/heartbeat")
                self.assertEqual(code, 200)
                self.assertTrue(hb_get["ok"])
                self.assertTrue(hb_get["enabled"])
                self.assertTrue(hb_get["running"])

                relay_state["writes"].clear()
                code, hb_run = _http_json(
                    f"{base}/heartbeat",
                    method="POST",
                    body={"action": "run_now"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(hb_run["ok"])
                self.assertEqual(hb_run["last_status"], "warning")
                self.assertGreaterEqual(len(hb_run["last_alerts"]), 3)
                # Strictly read-only: ZERO POST writes to Relay!
                self.assertEqual(relay_state["writes"], [])

                # Status reflects latest tick
                code, status2 = _http_json(f"{base}/status")
                self.assertEqual(code, 200)
                self.assertEqual(status2["personal_core"]["heartbeat_last_status"], "warning")
                self.assertTrue(status2["personal_core"]["heartbeat_last_tick_at"])

                # Toggle off & configure interval
                code, hb_toggle = _http_json(
                    f"{base}/heartbeat",
                    method="POST",
                    body={"action": "toggle"},
                )
                self.assertEqual(code, 200)
                self.assertFalse(hb_toggle["enabled"])

                code, hb_cfg = _http_json(
                    f"{base}/heartbeat",
                    method="POST",
                    body={"action": "configure", "enabled": True, "interval_seconds": 600},
                )
                self.assertEqual(code, 200)
                self.assertTrue(hb_cfg["enabled"])
                self.assertEqual(hb_cfg["interval_seconds"], 600)

                # Pause blocks heartbeat run_now without hitting Relay
                _http_json(f"{base}/control", method="POST", body={"action": "pause"})
                gets_before = len(relay_state["gets"])
                code, hb_paused = _http_json(
                    f"{base}/heartbeat",
                    method="POST",
                    body={"action": "run_now"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(hb_paused["tick"]["status"], "skipped_paused")
                self.assertEqual(len(relay_state["gets"]), gets_before)
                _http_json(f"{base}/control", method="POST", body={"action": "resume"})

                # Direct chat message addressed to Saber triggers conversational reply without task dispatch
                from saber_agent.daemon import RelaySseReactor

                reactor = RelaySseReactor(runtime)
                posted_replies: list[dict] = []

                def fake_get_thread(tid: str) -> dict:
                    return {
                        "thread": {"id": tid, "scope": "demo"},
                        "messages": [
                            {
                                "id": "msg-chat-1",
                                "actor": "owner",
                                "target": "saber",
                                "kind": "chat",
                                "text": "你能帮我做什么？",
                            }
                        ],
                    }

                def fake_post_message(tid: str, text: str, *, target=None, parent_id=None, key=None) -> dict:
                    posted_replies.append(
                        {"thread_id": tid, "text": text, "target": target, "parent_id": parent_id, "key": key}
                    )
                    return {"id": "msg-reply-1"}

                with mock.patch.object(runtime.relay_client, "get_thread", side_effect=fake_get_thread), \
                     mock.patch.object(runtime.relay_client, "post_message", side_effect=fake_post_message):
                    reactor._reply_to_chat_message("th-chat-1", "msg-chat-1", "owner", "saber")
                    self.assertEqual(len(posted_replies), 1)
                    self.assertEqual(posted_replies[0]["target"], "owner")
                    self.assertEqual(posted_replies[0]["parent_id"], "msg-chat-1")
                    self.assertIn("Saber 统筹官", posted_replies[0]["text"])
                    # Self-authored messages are strictly ignored (no infinite loop)
                    reactor.handle_event(
                        "message.created",
                        {"thread_id": "th-chat-1", "message_id": "msg-reply-1", "actor": "saber", "target": "owner"},
                    )
                    self.assertEqual(len(posted_replies), 1)
        finally:
            if daemon is not None:
                daemon.close_cleanly()
            relay_srv.shutdown()
            relay_srv.server_close()


if __name__ == "__main__":
    unittest.main()
