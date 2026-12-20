"""Comprehensive tests for Avalon v3.2:
1. 6-source read-only local quota & usage telemetry (Codex active/expired + state_5.sqlite,
   Claude Code, Hermes, OpenCode session+message fallback, Antigravity transcripts+summaries,
   OpenClaw $OPENCLAW_HOME + 0-activity) & 16 built-in subscriptions.
2. Model Gateway passive x-ratelimit-* / Retry-After response header hook -> AllowancesEngine.
3. 32+ multi-device capacity expansion across RoundTable, MCP schema, Orchestrator memory slice,
   Store coordinator 64-task cap, Context Inspector LIMIT 32, and 22+ Agent Adapters.
4. Owner-only Saber Personal Core loopback proxies (/api/saber/{skills,heartbeat,core-memory}).
"""
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from desk import (
    agent_adapters,
    allowances,
    context_inspector,
    handoff_mcp,
    roundtable,
    roundtable_orchestrator,
)
from desk.admin import init
from desk.allowances import AllowancesEngine, BUILTIN_SUBSCRIPTIONS
from desk.handoff_mcp import init_actor
from desk.model_gateway import Gateway, Handler as GatewayHandler
from desk.server import Relay
from desk.store import Fault, Store
from desk.worker import Client, RemoteError


def _iso(epoch):
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class LocalTelemetryAndSubscriptionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / ".relay"
        self.state.mkdir()
        self.home = self.root / "fake-home"
        self.home.mkdir()
        self.now = 1_796_700_000.0

    def _create_codex_state_db(self, rows):
        db = self.home / ".codex" / "state_5.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DROP TABLE IF EXISTS threads")
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, updated_at INTEGER, tokens_used INTEGER)")
            conn.executemany("INSERT INTO threads(id, updated_at, tokens_used) VALUES (?, ?, ?)", rows)
            conn.commit()
        return db

    def _write_codex_session(self, rel_name, records):
        p = self.home / ".codex" / "sessions" / rel_name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        return p

    def test_sixteen_builtin_subscriptions_and_exact_contract(self):
        self.assertEqual(len(BUILTIN_SUBSCRIPTIONS), 16)
        ids = {s["id"] for s in BUILTIN_SUBSCRIPTIONS}
        expected = {
            "codex", "claude", "antigravity", "hermes", "opencode", "openclaw",
            "copilot", "deepseek", "openrouter",
            "gemini_cli", "cursor", "windsurf", "qwen", "moonshot_kimi", "zhipu_glm", "minimax",
        }
        self.assertEqual(ids, expected)

        engine = AllowancesEngine(self.state, home=self.home, which=lambda _: None, environ={}, clock=lambda: self.now)
        snap = engine.snapshot(now=self.now)
        self.assertEqual(snap["summary"]["total_subscriptions"], 16)
        self.assertEqual(snap["summary"]["active_usage_count"], 0)
        valid_sources = {"gateway_header", "local_rate_limit", "local_usage", "gateway_ledger", "probe"}
        for sub in snap["subscriptions"]:
            self.assertIn(sub["telemetry_source"], valid_sources)
            self.assertIsInstance(sub["used_5h_tokens"], int)
            self.assertIsInstance(sub["used_7d_tokens"], int)
            self.assertIsInstance(sub["requests_7d"], int)
            self.assertIsInstance(sub["rate_limit_expired"], bool)
            self.assertIsInstance(sub["has_real_usage"], bool)
            self.assertIsInstance(sub["display_summary"], str)

    def test_codex_active_and_expired_rate_limits_plus_state_sqlite(self):
        # 1. Active rate_limits (resets_at > now) + state_5.sqlite tokens.
        future_reset = int(self.now + 3 * 86400)
        self._create_codex_state_db([
            ("t1", int(self.now - 3600), 1_200_000),
            ("t2", int(self.now - 2 * 86400), 274_242_574),
            ("t-old", int(self.now - 10 * 86400), 999_999_999),
        ])
        self._write_codex_session(
            "2026/12/07/live.jsonl",
            [
                {
                    "timestamp": _iso(self.now - 600),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "plan_type": "prolite",
                            "primary": {"used_percent": 68.0, "window_minutes": 10080, "resets_at": future_reset},
                            "secondary": None,
                            "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
                        },
                    },
                }
            ],
        )
        engine = AllowancesEngine(self.state, home=self.home, which=lambda _: None, environ={}, clock=lambda: self.now)
        snap = engine.snapshot(now=self.now)
        codex = {s["id"]: s for s in snap["subscriptions"]}["codex"]
        self.assertEqual(codex["telemetry_source"], "local_rate_limit")
        self.assertFalse(codex["rate_limit_expired"])
        self.assertTrue(codex["has_real_usage"])
        self.assertEqual(codex["status"], "ok")
        self.assertEqual(codex["display_summary"], "68% · 7d")
        self.assertEqual(codex["resets_at"], future_reset)
        self.assertEqual(codex["used_5h_tokens"], 1_200_000)
        self.assertEqual(codex["used_7d_tokens"], 275_442_574)
        self.assertEqual(codex["requests_7d"], 2)
        w7 = next(w for w in codex["windows"] if w["label"] == "7d")
        self.assertEqual(w7["resets_at"], future_reset)
        self.assertFalse(w7["expired"])
        self.assertEqual(w7["remaining_pct"], 32.0)

        # 2. Expired rate_limits (resets_at <= now): flagged expired, NOT shown as active live %,
        # falls back to real state_5.sqlite tokens!
        past_reset = int(self.now - 3600)
        self._create_codex_state_db([
            ("t2", int(self.now - 2 * 86400), 275_442_574),
        ])
        self._write_codex_session(
            "2026/12/07/live.jsonl",
            [
                {
                    "timestamp": _iso(self.now - 4000),
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "plan_type": "prolite",
                            "primary": {"used_percent": 96.0, "window_minutes": 10080, "resets_at": past_reset},
                            "secondary": None,
                        },
                    },
                }
            ],
        )
        # Bump mtime/size so mtime cache invalidates immediately.
        snap_exp = engine.snapshot(now=self.now)
        codex_exp = {s["id"]: s for s in snap_exp["subscriptions"]}["codex"]
        self.assertTrue(codex_exp["rate_limit_expired"])
        self.assertEqual(codex_exp["telemetry_source"], "local_usage")
        self.assertEqual(codex_exp["status"], "unknown")  # Expired 96% MUST NOT trigger critical!
        self.assertEqual(codex_exp["alerts"], [])
        self.assertEqual(codex_exp["display_summary"], "275M · 7d")
        self.assertTrue(codex_exp["has_real_usage"])
        w7_exp = next(w for w in codex_exp["windows"] if w["label"] == "7d")
        self.assertTrue(w7_exp["expired"])
        self.assertEqual(w7_exp["resets_at"], past_reset)
        self.assertIsNone(w7_exp["limit"])
        self.assertIsNone(w7_exp["remaining_pct"])

    def test_claude_hermes_opencode_antigravity_openclaw_collectors(self):
        # 1. Claude Code JSONL (with streaming duplicate message.id deduplication)
        claude_file = self.home / ".claude" / "projects" / "proj-a" / "sess1.jsonl"
        claude_file.parent.mkdir(parents=True)
        claude_lines = [
            {
                "timestamp": _iso(self.now - 1800),
                "message": {
                    "id": "msg_1",
                    "model": "claude-sonnet-4-5",
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 50,
                        "cache_read_input_tokens": 5000,
                        "cache_creation_input_tokens": 2000,
                    },
                },
            },
            # Final chunk of msg_1 with higher output_tokens should replace earlier chunk
            {
                "timestamp": _iso(self.now - 1790),
                "message": {
                    "id": "msg_1",
                    "model": "claude-sonnet-4-5",
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 400,
                        "cache_read_input_tokens": 5000,
                        "cache_creation_input_tokens": 2000,
                    },
                },
            },
            {
                "timestamp": _iso(self.now - 2 * 86400),
                "message": {
                    "id": "msg_2",
                    "model": "claude-opus-4-5",
                    "usage": {
                        "input_tokens": 10000,
                        "output_tokens": 2000,
                        "cache_read_input_tokens": 50000,
                        "cache_creation_input_tokens": 0,
                    },
                },
            },
        ]
        claude_file.write_text("\n".join(json.dumps(x) for x in claude_lines) + "\n", encoding="utf-8")

        # 2. Hermes state.db (session_model_usage)
        hermes_db = self.home / ".hermes" / "state.db"
        hermes_db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(hermes_db)) as conn:
            conn.execute(
                """
                CREATE TABLE session_model_usage (
                    session_id TEXT, model TEXT, billing_provider TEXT,
                    api_call_count INTEGER, input_tokens INTEGER, output_tokens INTEGER,
                    cache_read_tokens INTEGER, cache_write_tokens INTEGER, reasoning_tokens INTEGER,
                    estimated_cost_usd REAL, actual_cost_usd REAL, first_seen REAL, last_seen REAL
                )
                """
            )
            conn.execute(
                "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s1", "deepseek-v4", "custom", 42, 1_000_000, 200_000, 4_000_000, 0, 500_000, 0.45, 0.62, self.now - 3000, self.now - 600),
            )
            conn.execute(
                "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s2", "deepseek-v4", "custom", 18, 2_000_000, 300_000, 1_000_000, 0, 0, 0.38, 0.0, self.now - 3 * 86400, self.now - 2 * 86400),
            )
            conn.commit()

        # 3. OpenCode opencode.db with 0 tokens in session & message -> 40 messages 7d fallback!
        oc_db = self.home / ".local" / "share" / "opencode" / "opencode.db"
        oc_db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(oc_db)) as conn:
            conn.execute(
                """
                CREATE TABLE session (
                    id TEXT PRIMARY KEY, tokens_input INT, tokens_output INT,
                    tokens_reasoning INT, tokens_cache_read INT, tokens_cache_write INT,
                    cost REAL, time_created INT, time_updated INT
                )
                """
            )
            conn.execute("CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INT, time_updated INT, data TEXT)")
            t_ms = int((self.now - 36 * 3600) * 1000)
            for i in range(20):
                conn.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?)", (f"ses-{i}", 0, 0, 0, 0, 0, 0.0, t_ms, t_ms))
            for i in range(40):
                payload = json.dumps({"role": "assistant" if i % 2 == 0 else "user", "tokens": {"input": 0, "output": 0}, "cost": 0})
                conn.execute("INSERT INTO message VALUES (?,?,?,?,?)", (f"m-{i}", f"ses-{i//2}", t_ms + i * 1000, t_ms + i * 1000, payload))
            conn.commit()

        # 4. Antigravity: conversation_summaries.db ONLY first (verify "324 会话" fallback & zero title leak!)
        agy_dir = self.home / ".gemini" / "antigravity"
        agy_dir.mkdir(parents=True)
        cdb = agy_dir / "conversation_summaries.db"
        with closing(sqlite3.connect(cdb)) as conn:
            conn.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, status TEXT, last_modified_time TEXT)"
            )
            for i in range(324):
                st = "CASCADE_RUN_STATUS_RUNNING" if i < 3 else "CASCADE_RUN_STATUS_IDLE"
                mod = "2026-12-07 18:00:00.123456789+00:00" if i < 10 else "0001-01-01 00:00:00+00:00"
                conn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?)", (f"c-{i}", f"SECRET-TITLE-{i}", st, mod))
            conn.commit()

        # 5. OpenClaw via $OPENCLAW_HOME
        oclaw_home = self.root / "custom-openclaw-home"
        oclaw_sess = oclaw_home / "agents" / "main" / "sessions" / "run1.jsonl"
        oclaw_sess.parent.mkdir(parents=True)
        oclaw_sess.write_text(
            json.dumps({
                "timestamp": _iso(self.now - 1200),
                "message": {
                    "usage": {
                        "input": 40_000,
                        "output": 10_000,
                        "cacheRead": 50_000,
                        "totalTokens": 100_000,
                        "cost": {"total": 0.25},
                    }
                },
            }) + "\n",
            encoding="utf-8",
        )

        engine = AllowancesEngine(
            self.state,
            home=self.home,
            which=lambda _: None,
            environ={"OPENCLAW_HOME": str(oclaw_home)},
            clock=lambda: self.now,
        )
        snap = engine.snapshot(now=self.now)
        raw_dump = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("SECRET-TITLE", raw_dump)
        self.assertNotIn(str(self.home), raw_dump)
        self.assertNotIn(str(oclaw_home), raw_dump)

        subs = {s["id"]: s for s in snap["subscriptions"]}
        self.assertEqual(snap["summary"]["active_usage_count"], 5)

        # Claude assertions
        cl = subs["claude"]
        self.assertEqual(cl["telemetry_source"], "local_usage")
        self.assertEqual(cl["used_5h_tokens"], 8400)
        self.assertEqual(cl["used_7d_tokens"], 70400)
        self.assertEqual(cl["requests_7d"], 2)
        self.assertGreater(cl["estimated_cost_7d_usd"], 0.0)
        self.assertEqual(cl["display_summary"], "8.4K · 5h")

        # Hermes assertions (5.7M in 5h, actual_cost + estimated_cost = $1.00)
        hm = subs["hermes"]
        self.assertEqual(hm["used_5h_tokens"], 5_700_000)
        self.assertEqual(hm["used_7d_tokens"], 9_000_000)
        self.assertEqual(hm["requests_7d"], 60)
        self.assertAlmostEqual(hm["estimated_cost_7d_usd"], 1.0, places=4)
        self.assertEqual(hm["display_summary"], "5.7M · 5h")

        # OpenCode assertions (0 tokens -> 40 次 · 7d message fallback)
        oc = subs["opencode"]
        self.assertTrue(oc["has_real_usage"])
        self.assertEqual(oc["used_7d_tokens"], 0)
        self.assertEqual(oc["requests_7d"], 40)
        self.assertEqual(oc["display_summary"], "40 次 · 7d")

        # Antigravity assertions (conversation_summaries.db fallback -> 324 会话)
        agy = subs["antigravity"]
        self.assertTrue(agy["has_real_usage"])
        self.assertEqual(agy["conversations_total"], 324)
        self.assertEqual(agy["conversations_running"], 3)
        self.assertEqual(agy["display_summary"], "324 会话")

        # Now add a live Antigravity transcript -> upgrades to 5h token summary!
        tf = agy_dir / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
        tf.parent.mkdir(parents=True)
        tf.write_text(
            json.dumps({
                "created_at": _iso(self.now - 900),
                "input_tokens": 800_000,
                "output_tokens": 50_000,
                "cache_read_tokens": 350_000,
            }) + "\n",
            encoding="utf-8",
        )
        snap2 = engine.snapshot(now=self.now)
        agy2 = {s["id"]: s for s in snap2["subscriptions"]}["antigravity"]
        self.assertEqual(agy2["used_5h_tokens"], 1_200_000)
        self.assertEqual(agy2["display_summary"], "1.2M · 5h")

        # OpenClaw assertions
        oclaw = subs["openclaw"]
        self.assertTrue(oclaw["has_real_usage"])
        self.assertEqual(oclaw["used_5h_tokens"], 100_000)
        self.assertAlmostEqual(oclaw["estimated_cost_7d_usd"], 0.25, places=4)
        self.assertEqual(oclaw["display_summary"], "100K · 5h")

    def test_openclaw_zero_recent_activity_and_corrupt_file_resilience(self):
        # OpenClaw dir exists with only old activity (>7d ago)
        oclaw_home = self.root / "idle-openclaw"
        old_file = oclaw_home / ".openclaw" / "agents" / "main" / "sessions" / "old.jsonl"
        old_file.parent.mkdir(parents=True)
        old_file.write_text(
            json.dumps({"timestamp": _iso(self.now - 30 * 86400), "message": {"usage": {"totalTokens": 5000}}}) + "\n",
            encoding="utf-8",
        )
        # Corrupt SQLite & corrupt JSONL files must NOT crash snapshot()
        bad_db = self.home / ".hermes" / "state.db"
        bad_db.parent.mkdir(parents=True)
        bad_db.write_bytes(b"not-a-valid-sqlite-database-at-all")
        bad_jsonl = self.home / ".claude" / "projects" / "p" / "broken.jsonl"
        bad_jsonl.parent.mkdir(parents=True)
        bad_jsonl.write_text("{broken json\nnot json\n", encoding="utf-8")

        engine = AllowancesEngine(
            self.state,
            home=self.home,
            which=lambda _: None,
            environ={"OPENCLAW_HOME": str(oclaw_home)},
            clock=lambda: self.now,
        )
        snap = engine.snapshot(now=self.now)
        subs = {s["id"]: s for s in snap["subscriptions"]}
        self.assertTrue(subs["openclaw"]["detected"])
        self.assertFalse(subs["openclaw"]["has_real_usage"])
        self.assertEqual(subs["openclaw"]["used_7d_tokens"], 0)
        self.assertEqual(subs["openclaw"]["display_summary"], "已检出")
        self.assertFalse(subs["hermes"]["has_real_usage"])
        self.assertFalse(subs["claude"]["has_real_usage"])

    def test_opencode_windows_appdata_path(self):
        appdata = self.root / "WinAppData"
        oc_db = appdata / "opencode" / "opencode.db"
        oc_db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(oc_db)) as conn:
            conn.execute("CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INT, time_updated INT, data TEXT)")
            t_ms = int((self.now - 1000) * 1000)
            for i in range(5):
                conn.execute("INSERT INTO message VALUES (?,?,?,?,?)", (f"m{i}", "s1", t_ms, t_ms, '{"role":"assistant"}'))
            conn.commit()
        engine = AllowancesEngine(
            self.state,
            home=self.home,
            which=lambda _: None,
            environ={"APPDATA": str(appdata)},
            clock=lambda: self.now,
        )
        snap = engine.snapshot(now=self.now)
        oc = {s["id"]: s for s in snap["subscriptions"]}["opencode"]
        self.assertTrue(oc["detected"])
        self.assertEqual(oc["requests_7d"], 5)
        self.assertEqual(oc["display_summary"], "5 次 · 7d")


class ModelGatewayHeaderHookTests(unittest.TestCase):
    def test_gateway_feeds_upstream_ratelimit_headers_to_allowances(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / ".relay"
            state.mkdir()
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            engine = AllowancesEngine(state, home=fake_home, which=lambda _: None, environ={})

            call_count = {"n": 0}

            class StubUpstream(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    self.rfile.read(length)
                    call_count["n"] += 1
                    if call_count["n"] == 1:
                        body = json.dumps({
                            "id": "chatcmpl-1",
                            "object": "chat.completion",
                            "model": "gpt-5-codex",
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
                        }).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("x-ratelimit-limit-tokens", "100000")
                        self.send_header("x-ratelimit-remaining-tokens", "15000")
                        self.send_header("x-ratelimit-reset-tokens", "2h")
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        body = json.dumps({"error": {"message": "rate limited"}}).encode("utf-8")
                        self.send_response(429)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Retry-After", "180")
                        self.end_headers()
                        self.wfile.write(body)

            upstream = HTTPServer(("127.0.0.1", 0), StubUpstream)
            t_up = threading.Thread(target=upstream.serve_forever, daemon=True)
            t_up.start()

            gw_key = "test-gateway-key-0123456789abcdef"
            env = {
                "RELAYDESK_MODEL_KEY": gw_key,
                "UPSTREAM_URL": f"http://127.0.0.1:{upstream.server_port}/v1",
            }
            cfg = {
                "usage_db": str(state / "gateway-usage.sqlite"),
                "models": {
                    "codex-pool": {
                        "model": "gpt-5-codex",
                        "provider": "openai",
                        "base_url_env": "UPSTREAM_URL",
                        "protocols": ["chat"],
                    },
                    "claude-pool": {
                        "model": "claude-sonnet-4-5",
                        "provider": "anthropic",
                        "base_url_env": "UPSTREAM_URL",
                        "protocols": ["chat"],
                    },
                },
            }
            gateway = Gateway(cfg, env, allowances_engine=engine)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler)
            srv.gateway = gateway
            t_gw = threading.Thread(target=srv.serve_forever, daemon=True)
            t_gw.start()
            try:
                def post_chat(alias):
                    payload = json.dumps({"model": alias, "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
                    with closing(HTTPConnection("127.0.0.1", srv.server_port, timeout=5)) as conn:
                        conn.request(
                            "POST",
                            "/v1/chat/completions",
                            body=payload,
                            headers={"Authorization": "Bearer " + gw_key, "Content-Type": "application/json"},
                        )
                        resp = conn.getresponse()
                        return resp.status, resp.read()

                st1, _ = post_chat("codex-pool")
                self.assertEqual(st1, 200)
                snap1 = engine.snapshot()
                codex = {s["id"]: s for s in snap1["subscriptions"]}["codex"]
                self.assertEqual(codex["source"], "header")
                self.assertEqual(codex["telemetry_source"], "gateway_header")
                self.assertEqual(codex["status"], "warning")  # 85% used >= 80%
                self.assertEqual(codex["display_summary"], "85% · 5h")
                self.assertIsNotNone(codex["resets_at"])

                # 429 Retry-After header also feeds Layer 1!
                st2, _ = post_chat("claude-pool")
                self.assertEqual(st2, 429)
                snap2 = engine.snapshot()
                claude = {s["id"]: s for s in snap2["subscriptions"]}["claude"]
                self.assertEqual(claude["telemetry_source"], "gateway_header")
                self.assertEqual(claude["status"], "critical")
                self.assertEqual(claude["display_summary"], "100% · 5h")
            finally:
                srv.shutdown()
                srv.server_close()
                t_gw.join(timeout=3)
                upstream.shutdown()
                upstream.server_close()
                t_up.join(timeout=3)
                for attr in ("usage_ledger", "usage"):
                    ledger = getattr(gateway, attr, None)
                    if ledger is not None and hasattr(ledger, "close"):
                        ledger.close()


class CapacityScaleAndAdaptersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = init(self.root / ".relay", seed_demo=True)

    def test_agent_adapters_expanded_to_at_least_22_with_clean_sync(self):
        self.assertGreaterEqual(len(agent_adapters.AGENT_SPECS), 22)
        ids = {spec["id"] for spec in agent_adapters.AGENT_SPECS}
        required_new = {"cursor", "copilot", "windsurf", "cline", "roo_code", "qwen_code", "trae", "kiro", "nanobot", "zeroclaw"}
        self.assertTrue(required_new.issubset(ids), f"missing adapters: {required_new - ids}")

        fake_home = self.root / "adapter-home"
        fake_home.mkdir()
        report = agent_adapters.list_agents(
            state=self.state,
            repo_root=self.root,
            home=fake_home,
            path_env="",
            use_cache=False,
        )
        self.assertGreaterEqual(report["summary"]["total"], 22)
        by_id = {a["id"]: a for a in report["agents"]}
        for aid in required_new:
            self.assertIn(aid, by_id)
            self.assertTrue(by_id[aid]["mcp_snippet"], f"empty mcp_snippet for {aid}")
            preview = agent_adapters.sync_agent(aid, mode="mcp", dry_run=True, home=fake_home)
            self.assertTrue(preview["changed"])
            self.assertNotIn(str(fake_home), preview["diff"])

    def test_roundtable_32_seats_24_rounds_32_materials_32_batch_and_mcp_schema(self):
        self.assertEqual(roundtable.MAX_AI_PARTICIPANTS, 32)
        self.assertEqual(roundtable.MAX_MAX_ROUNDS, 24)
        self.assertEqual(roundtable.MAX_BATCH_ITEMS, 32)
        self.assertEqual(roundtable.MAX_MATERIALS, 32)

        # Verify MCP schema updated to 32 / 24 / 32
        tools = {t["name"]: t for t in handoff_mcp.TOOLS}
        rt_props = tools["roundtable_create"]["inputSchema"]["properties"]
        self.assertEqual(rt_props["participants"]["maxItems"], 32)
        self.assertEqual(rt_props["materials"]["maxItems"], 32)
        self.assertEqual(rt_props["max_rounds"]["maximum"], 24)
        self.assertEqual(tools["roundtable_spawn_batch"]["inputSchema"]["properties"]["items"]["maxItems"], 32)

        # Add enough agents for 32 seats + 1 overflow
        for i in range(1, 31):
            init_actor(self.state, f"node{i}", name=f"Node {i}", location="LAN", scopes=["demo"])

        relay = Relay(("127.0.0.1", 0), self.state)
        t = threading.Thread(target=relay.serve_forever, daemon=True)
        t.start()
        self.addCleanup(relay.server_close)
        self.addCleanup(relay.shutdown)
        owner = Client(f"http://127.0.0.1:{relay.server_port}", (self.state / "tokens/owner").read_text().strip())

        seats_32 = ["backend", "expert", *[f"node{i}" for i in range(1, 31)]]
        mats_32 = [{"source": f"m{i}", "text": f"公开摘要 {i}"} for i in range(32)]
        rt = owner.call("/api/roundtables", {
            "topic": "32 席位 24 轮 32 材料压测",
            "participants": seats_32,
            "materials": mats_32,
            "max_rounds": 24,
        })
        self.assertEqual(len(rt["participants"]), 33)  # moderator + 32 AI
        self.assertEqual(rt["max_rounds"], 24)
        self.assertEqual(len(rt["materials"]), 32)

        # 33 materials rejected
        with self.assertRaises(RemoteError) as err_mat:
            owner.call("/api/roundtables", {
                "topic": "33 材料拒绝",
                "participants": ["backend"],
                "materials": [{"source": f"m{i}", "text": "x"} for i in range(33)],
            })
        self.assertEqual(err_mat.exception.status, 400)

        # 32 batch items accepted; 33 rejected
        items_32 = [
            {"kind": "dispatch_task", "target": "backend", "goal": f"批量子任务 #{i}", "acceptance": "通过"}
            for i in range(32)
        ]
        batch = owner.call(f"/api/roundtables/{rt['id']}/spawn-batch", {"items": items_32, "key": "b32"})
        self.assertEqual(batch["count"], 32)

        with self.assertRaises(RemoteError) as err_b:
            owner.call(f"/api/roundtables/{rt['id']}/spawn-batch", {
                "items": [*items_32, {"kind": "dispatch_task", "target": "backend", "goal": "超额", "acceptance": "ok"}],
                "key": "b33",
            })
        self.assertEqual(err_b.exception.status, 400)

    def test_orchestrator_memory_slice_24_and_context_inspector_limit_32(self):
        # Orchestrator prompt includes up to 24 project_memory entries (was 12).
        rt_stub = {
            "id": "rt-1",
            "topic": "记忆容量核验",
            "round_number": 1,
            "max_rounds": 4,
            "participants": [{"actor": "owner", "role": "moderator"}, {"actor": "backend", "role": "participant", "seat_role": "engineer"}],
            "materials": [],
            "turns": [],
        }
        mems = [{"project": "avalon", "kind": "architecture", "summary": f"MEM-ITEM-{i:02d}", "ref": ""} for i in range(30)]
        prompt = roundtable_orchestrator.build_debate_prompt(
            rt_stub,
            actor="backend",
            seat_role="engineer",
            project_context={"projects": [], "project_memory": mems},
        )
        self.assertIn("MEM-ITEM-23", prompt)
        self.assertNotIn("MEM-ITEM-24", prompt)

        # Context Inspector summarizes >12 (up to 32) active roundtables and handoffs.
        relay = Relay(("127.0.0.1", 0), self.state)
        t = threading.Thread(target=relay.serve_forever, daemon=True)
        t.start()
        self.addCleanup(relay.server_close)
        self.addCleanup(relay.shutdown)
        owner = Client(f"http://127.0.0.1:{relay.server_port}", (self.state / "tokens/owner").read_text().strip())

        for i in range(16):
            owner.call("/api/roundtables", {"topic": f"圆桌-{i}", "participants": ["backend"], "key": f"ci-rt-{i}"})
            owner.call("/api/handoffs", {
                "to_actor": "backend",
                "project": "avalon",
                "goal": f"交接-{i}",
                "gave": [{"kind": "architecture", "summary": f"概要 {i}"}],
                "withheld": [],
                "key": f"ci-ho-{i}",
            })
        anatomy = context_inspector.summarize_workspace(relay)
        self.assertEqual(anatomy["sources"]["active_roundtables"], 16)
        self.assertEqual(anatomy["sources"]["active_handoffs"], 16)

    def test_store_coordinator_64_task_cap_vs_regular_24(self):
        identities = {
            "owner": {"role": "user", "scopes": ["demo"]},
            "saber": {"role": "agent", "scopes": ["demo"], "coordinator": True},
            "backend": {"role": "agent", "scopes": ["demo"]},
        }
        store = Store(self.root / "cap.sqlite", identities)
        # Regular owner thread hits cap at 24 tasks; 25th fails with 409.
        th_reg = store.handle("owner", "POST", "/api/threads", {"title": "regular", "scope": "demo", "key": "th-reg"})["id"]
        for i in range(24):
            store.handle("owner", "POST", f"/api/threads/{th_reg}/tasks", {
                "target": "backend", "goal": f"task {i}", "hint": "h",
                "acceptance": "ok", "action": "inspect", "version": "v1", "key": f"reg-{i}",
            })
        with self.assertRaises(Fault) as reg_err:
            store.handle("owner", "POST", f"/api/threads/{th_reg}/tasks", {
                "target": "backend", "goal": "task 25", "hint": "h",
                "acceptance": "ok", "action": "inspect", "version": "v1", "key": "reg-25",
            })
        self.assertEqual(reg_err.exception.status, 409)

        # Coordinator (saber) thread allows up to 64 tasks; 65th fails with 409.
        th_coord = store.handle("owner", "POST", "/api/threads", {"title": "coord", "scope": "demo", "key": "th-coord"})["id"]
        for i in range(64):
            store.handle("saber", "POST", f"/api/threads/{th_coord}/tasks", {
                "target": "backend", "goal": f"coord task {i}", "hint": "h",
                "acceptance": "ok", "action": "inspect", "version": "v1", "key": f"coord-{i}",
            })
        with self.assertRaises(Fault) as coord_err:
            store.handle("saber", "POST", f"/api/threads/{th_coord}/tasks", {
                "target": "backend", "goal": "coord task 65", "hint": "h",
                "acceptance": "ok", "action": "inspect", "version": "v1", "key": "coord-65",
            })
        self.assertEqual(coord_err.exception.status, 409)


class SaberPersonalCoreProxyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = init(Path(self.tmp.name) / ".relay", seed_demo=True)
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.relay.saber_port = 1  # Offline by default
        self.thread = threading.Thread(target=self.relay.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)
        self.owner_tok = (self.state / "tokens/owner").read_text(encoding="utf-8").strip()
        self.agent_tok = (self.state / "tokens/backend").read_text(encoding="utf-8").strip()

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
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8")) if raw else {}

    def test_saber_personal_core_auth_offline_fallbacks_and_live_token_isolation(self):
        # 1. Auth & role gates (401 unauth, 403 non-owner agent, 405 wrong method)
        for method, path, body in (
            ("GET", "/api/saber/skills", None),
            ("GET", "/api/saber/heartbeat", None),
            ("POST", "/api/saber/heartbeat", {"action": "run_now"}),
            ("GET", "/api/saber/core-memory", None),
            ("POST", "/api/saber/core-memory", {"block": "active_focus", "content": "v3.2"}),
        ):
            self.assertEqual(self._http(method, path, body)[0], 401)
            self.assertEqual(self._http(method, path, body, token=self.agent_tok)[0], 403)
        self.assertEqual(self._http("POST", "/api/saber/skills", {}, token=self.owner_tok)[0], 405)

        # 2. Exact offline fallbacks when sidecar is unreachable
        st, sk = self._http("GET", "/api/saber/skills", token=self.owner_tok)
        self.assertEqual((st, sk), (200, {"ok": True, "skills": [], "count": 0, "running": False}))

        st, hb = self._http("GET", "/api/saber/heartbeat", token=self.owner_tok)
        self.assertEqual(
            (st, hb),
            (200, {
                "ok": True,
                "enabled": False,
                "interval_seconds": 1800,
                "last_tick_at": "",
                "last_status": "offline",
                "last_alerts": [],
                "history": [],
                "running": False,
            }),
        )

        st, cm = self._http("GET", "/api/saber/core-memory", token=self.owner_tok)
        self.assertEqual((st, cm), (200, {"ok": True, "blocks": {}, "fts5_enabled": False, "running": False}))

        self.assertEqual(self._http("POST", "/api/saber/heartbeat", {"action": "run_now"}, token=self.owner_tok)[0], 503)
        self.assertEqual(
            self._http("POST", "/api/saber/core-memory", {"block": "active_focus", "content": "x"}, token=self.owner_tok)[0],
            503,
        )

        # 3. Live stub sidecar forwarding & SEC-P0-05 internal Bearer auth / token isolation
        seen_auth = []
        seen_cookies = []
        seen_posts = []

        class StubPersonalCore(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, data):
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                seen_auth.append(self.headers.get("Authorization"))
                seen_cookies.append(self.headers.get("Cookie"))
                if self.path.startswith("/skills"):
                    return self._send(200, {"ok": True, "skills": [{"name": "avalon-ops"}], "count": 1, "running": True})
                if self.path.startswith("/heartbeat"):
                    return self._send(200, {
                        "ok": True, "enabled": True, "interval_seconds": 1800,
                        "last_tick_at": "2026-12-07T20:00:00Z", "last_status": "ok",
                        "last_alerts": [], "history": [{"status": "ok"}], "running": True,
                    })
                if self.path.startswith("/core-memory"):
                    return self._send(200, {"ok": True, "blocks": {"active_focus": "v3.2"}, "fts5_enabled": True, "running": True})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                seen_auth.append(self.headers.get("Authorization"))
                seen_cookies.append(self.headers.get("Cookie"))
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                seen_posts.append((self.path, body))
                if self.path == "/heartbeat":
                    return self._send(200, {"ok": True, "enabled": body.get("enabled", True), "last_status": "ok", "running": True})
                if self.path == "/core-memory":
                    return self._send(200, {"ok": True, "blocks": {body.get("block"): body.get("content")}, "fts5_enabled": True, "running": True})
                return self._send(404, {"error": "not found"})

        stub = HTTPServer(("127.0.0.1", 0), StubPersonalCore)
        t_stub = threading.Thread(target=stub.serve_forever, daemon=True)
        t_stub.start()
        self.addCleanup(stub.server_close)
        self.addCleanup(stub.shutdown)
        self.relay.saber_port = stub.server_port

        # Without tokens/saber, loopback SEC-P0-05 falls back to local tokens/owner.
        st, sk_live = self._http("GET", "/api/saber/skills", token=self.owner_tok)
        self.assertEqual((st, sk_live["count"], sk_live["running"]), (200, 1, True))
        self.assertEqual(seen_auth[-1], f"Bearer {self.owner_tok}")

        # Once dedicated tokens/saber is present, Relay MUST prefer it and never forward owner_tok or Cookie.
        saber_internal_tok = "synthetic-saber-internal-bearer-v35"
        (self.state / "tokens/saber").write_text(saber_internal_tok + "\n", encoding="utf-8")

        st, hb_live = self._http("GET", "/api/saber/heartbeat", token=self.owner_tok)
        self.assertEqual((st, hb_live["enabled"], hb_live["last_status"]), (200, True, "ok"))

        st, hb_post = self._http("POST", "/api/saber/heartbeat", {"action": "toggle", "enabled": False}, token=self.owner_tok)
        self.assertEqual((st, hb_post["ok"], hb_post["enabled"]), (200, True, False))

        st, cm_live = self._http("GET", "/api/saber/core-memory", token=self.owner_tok)
        self.assertEqual((st, cm_live["fts5_enabled"], cm_live["blocks"]["active_focus"]), (200, True, "v3.2"))

        st, cm_post = self._http("POST", "/api/saber/core-memory", {"block": "owner_profile", "content": "架构师"}, token=self.owner_tok)
        self.assertEqual((st, cm_post["ok"], cm_post["blocks"]["owner_profile"]), (200, True, "架构师"))

        # Confirm SEC-P0-05 internal Bearer auth is isolated from owner_tok and Cookie is never leaked.
        self.assertEqual(len(seen_auth), 5)
        self.assertEqual(seen_auth[1:], [f"Bearer {saber_internal_tok}"] * 4)
        self.assertTrue(all(c is None for c in seen_cookies), f"leaked cookies: {seen_cookies}")
        self.assertEqual(len(seen_posts), 2)


if __name__ == "__main__":
    unittest.main()
