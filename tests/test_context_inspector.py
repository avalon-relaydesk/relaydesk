"""Unit and HTTP tests for desk.context_inspector (Context Window Anatomy Analyzer)."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest

from desk.admin import init
from desk.context_inspector import (
    DEFAULT_CONTEXT_LIMIT,
    KNOWN_MODEL_WINDOWS,
    MAX_CONTEXT_LIMIT,
    analyze_payload,
    estimate_tokens,
    handle as handle_context_anatomy,
    handle_settings_get,
    handle_settings_put,
    load_context_settings,
    load_gateway_model_windows,
    resolve_context_limit,
    resolve_model_max_context,
    save_context_settings,
)
from desk.model_usage import UsageLedger, UsageRecord
from desk.roundtable_compaction import (
    assemble_layered_prompt_context,
    maybe_compact_turns,
    resolve_roundtable_budgets,
)
from desk.roundtable_orchestrator import build_debate_prompt
from desk.server import Relay
from desk.store import Fault
from saber_agent.config import SaberConfig


class ContextInspectorUnitTests(unittest.TestCase):
    def test_openai_payload_segments_cache_and_leanness(self):
        payload = {
            "context_limit": 128000,
            "tools": [
                {"type": "function", "function": {"name": f"mcp_tool_{i}", "description": "Inspect workspace state " * 40}}
                for i in range(20)
            ],
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are Avalon assistant. Timestamp 2026-12-03T19:00:00Z.\n"
                        "<skills>\n- verify-avalon: runs verification checks across gateway and relay.\n</skills>"
                    ),
                },
                {"role": "user", "content": "Please inspect the diff:\ndiff --git a/app.py b/app.py\n" + "+line\n" * 80},
                {"role": "tool", "content": "stdout log line " * 1200},
                {"role": "assistant", "content": "分析完成，发现 2 个需要优化的上下文瓶颈。"},
            ],
            "usage": {"prompt_tokens_details": {"cached_tokens": 200}},
        }
        result = analyze_payload(payload)
        for key in (
            "system_tokens",
            "mcp_tools_tokens",
            "skills_tokens",
            "files_tokens",
            "tool_output_tokens",
            "chat_tokens",
            "cached_tokens",
            "total_tokens",
            "cache_score",
            "leanness_score",
            "tips",
            "segments",
        ):
            self.assertIn(key, result)

        self.assertGreater(result["system_tokens"], 0)
        self.assertGreater(result["mcp_tools_tokens"], 0)
        self.assertGreater(result["skills_tokens"], 0)
        self.assertGreater(result["files_tokens"], 0)
        self.assertGreater(result["tool_output_tokens"], 0)
        self.assertGreater(result["chat_tokens"], 0)
        self.assertEqual(result["cached_tokens"], 200)
        self.assertEqual(
            result["total_tokens"],
            result["system_tokens"]
            + result["mcp_tools_tokens"]
            + result["skills_tokens"]
            + result["files_tokens"]
            + result["tool_output_tokens"]
            + result["chat_tokens"],
        )
        self.assertTrue(0 <= result["cache_score"] <= 100)
        self.assertTrue(0 <= result["leanness_score"] <= 100)
        # Volatile timestamp in system prompt + large tool output should produce concrete tips.
        tips_text = " ".join(result["tips"]).lower()
        self.assertIn("timestamp", tips_text)
        self.assertIn("tool output", tips_text)

    def test_anthropic_cached_blocks_yield_high_cache_and_leanness_scores(self):
        payload = {
            "system": [
                {"type": "text", "text": "Stable system instructions for Avalon reviewer. " * 20, "cache_control": {"type": "ephemeral"}},
            ],
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Short question about release checklist."}]},
            ],
        }
        res = analyze_payload(payload)
        self.assertGreaterEqual(res["cache_score"], 80)
        self.assertGreaterEqual(res["leanness_score"], 90)
        self.assertGreater(res["cached_tokens"], 0)

    def test_estimate_tokens_handles_cjk_and_empty(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens(None), 0)
        self.assertGreater(estimate_tokens("阿瓦隆星海理想乡上下文分析"), 5)


class ContextInspectorHTTPTests(unittest.TestCase):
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
        self.agent_token = (self.state / "tokens/backend").read_text(encoding="utf-8").strip()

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
            return resp.status, resp.read()

    def test_owner_only_and_workspace_summary_with_live_sessions_and_gateway_ledger(self):
        # Auth & role gates
        self.assertEqual(self._http("GET", "/api/context-anatomy")[0], 401)
        self.assertEqual(self._http("GET", "/api/context-anatomy", token=self.agent_token)[0], 403)
        self.assertEqual(self._http("POST", "/api/context-anatomy/analyze", {"text": "hi"}, token=self.agent_token)[0], 403)
        self.assertEqual(self._http("POST", "/api/context-anatomy", {}, token=self.owner_token)[0], 405)
        self.assertEqual(self._http("GET", "/api/context-anatomy/analyze", token=self.owner_token)[0], 405)

        # Fresh workspace without roundtable/handoff tables still returns 200 cleanly
        st, raw = self._http("GET", "/api/context-anatomy", token=self.owner_token)
        self.assertEqual(st, 200)
        empty_snap = json.loads(raw)
        self.assertEqual(empty_snap["total_tokens"], 0)
        self.assertEqual(empty_snap["sources"]["active_roundtables"], 0)
        self.assertEqual(empty_snap["sources"]["active_handoffs"], 0)

        # Create a real roundtable, a real structured handoff, and a gateway usage ledger entry
        st, raw = self._http(
            "POST",
            "/api/roundtables",
            {
                "topic": "Inspect context efficiency for release",
                "participants": ["backend", "expert"],
                "materials": [{"source": "notes.md", "text": "Architecture overview " * 30}],
                "key": "rt-ctx-1",
            },
            token=self.owner_token,
        )
        self.assertEqual(st, 200, raw)

        st, raw = self._http(
            "POST",
            "/api/threads",
            {"key": "ctx-thread", "title": "Handoff thread", "scope": "demo"},
            token=self.owner_token,
        )
        self.assertEqual(st, 200)
        tid = json.loads(raw)["id"]

        st, raw = self._http(
            "POST",
            "/api/handoffs",
            {
                "thread_id": tid,
                "project": "avalon-core",
                "to_actor": "backend",
                "goal": "Verify context analyzer",
                "gave": [{"kind": "status", "summary": "All baseline checks passed."}],
                "withheld": [{"item": "raw logs", "reason": "unnecessary noise"}],
                "next_steps": ["Run unit tests"],
                "key": "ho-ctx-1",
            },
            token=self.owner_token,
        )
        self.assertEqual(st, 200, raw)

        ledger = UsageLedger(self.state / "gateway-usage.sqlite")
        self.addCleanup(ledger.close)
        ledger.record(UsageRecord(
            alias="smart-pool", model="claude-sonnet", upstream_name="anthropic",
            protocol="messages", agent="claude", status=200,
            prompt_tokens=4000, completion_tokens=500, cached_tokens=3000,
        ))

        st, raw = self._http("GET", "/api/context-anatomy", token=self.owner_token)
        self.assertEqual(st, 200)
        snap = json.loads(raw)
        self.assertEqual(snap["sources"]["active_roundtables"], 1)
        self.assertEqual(snap["sources"]["active_handoffs"], 1)
        self.assertEqual(snap["sources"]["recent_gateway_requests"], 1)
        self.assertGreater(snap["total_tokens"], 0)
        self.assertEqual(snap["gateway_recent"]["cache_hit_pct"], 75.0)
        # Never echo raw material strings in workspace summary
        self.assertNotIn("Architecture overview Architecture overview", raw.decode("utf-8"))

        # Interactive analyzer endpoint
        st, raw = self._http(
            "POST",
            "/api/context-anatomy/analyze",
            {
                "system": "You are a concise reviewer.",
                "skills": ["verify-avalon"],
                "messages": [{"role": "user", "content": "secret prompt text should not be echoed"}],
            },
            token=self.owner_token,
        )
        self.assertEqual(st, 200)
        analyzed = json.loads(raw)
        self.assertGreater(analyzed["total_tokens"], 0)
        self.assertNotIn("secret prompt text", raw.decode("utf-8"))

    def test_settings_http_endpoints_sse_and_query_model_alias(self):
        # Owner-only auth gates on /api/context-anatomy/settings
        self.assertEqual(self._http("GET", "/api/context-anatomy/settings")[0], 401)
        self.assertEqual(self._http("GET", "/api/context-anatomy/settings", token=self.agent_token)[0], 403)
        self.assertEqual(
            self._http("POST", "/api/context-anatomy/settings", {"default_context_limit": 512000}, token=self.agent_token)[0],
            403,
        )
        self.assertEqual(self._http("DELETE", "/api/context-anatomy/settings", token=self.owner_token)[0], 405)

        # Configure gateway.json with explicit context_window values
        gw_dir = self.state / "model-profiles"
        gw_dir.mkdir(parents=True, exist_ok=True)
        (gw_dir / "gateway.json").write_text(
            json.dumps(
                {
                    "models": {
                        "custom-pool": {
                            "upstreams": [
                                {"name": "a", "model": "claude-sonnet-4-20250514", "context_window": 200000},
                                {"name": "b", "model": "local-qwen-32k", "context_window": 32768},
                            ]
                        },
                        "strict-32k": {
                            "model": "local-small-model",
                            "context_window": 32768,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        # GET settings returns defaults, KNOWN_MODEL_WINDOWS, and gateway_windows
        st, raw = self._http("GET", "/api/context-anatomy/settings", token=self.owner_token)
        self.assertEqual(st, 200, raw)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertEqual(body["settings"]["default_context_limit"], DEFAULT_CONTEXT_LIMIT)
        self.assertEqual(body["settings"]["warn_pct"], 70)
        self.assertEqual(body["settings"]["compact_suggest_pct"], 75)
        self.assertEqual(body["settings"]["crit_pct"], 90)
        self.assertIn("gpt-4.1", body["model_windows"])
        self.assertEqual(body["gateway_windows"]["custom-pool"], 200000)
        self.assertEqual(body["gateway_windows"]["local-qwen-32k"], 32768)
        self.assertEqual(body["gateway_windows"]["strict-32k"], 32768)

        # Subscribe to EventBus and update settings via POST (and verify PUT dispatch via handle)
        with self.relay.event_bus.subscribe(is_owner=True, event_types=("context.*",)) as sub:
            st, raw = self._http(
                "POST",
                "/api/context-anatomy/settings",
                {
                    "default_context_limit": 512000,
                    "model_overrides": {
                        "gpt-4o": 256000,
                        "strict-32k": 65536,
                    },
                    "warn_pct": 60,
                    "compact_suggest_pct": 65,
                    "crit_pct": 85,
                    "roundtable_raw_budget_bytes": 16384,
                    "roundtable_total_budget_bytes": 32768,
                    "saber_max_history_tokens": 12000,
                },
                token=self.owner_token,
            )
            self.assertEqual(st, 200, raw)
            saved_resp = json.loads(raw)
            self.assertTrue(saved_resp["ok"])
            self.assertEqual(saved_resp["settings"]["default_context_limit"], 512000)
            self.assertEqual(saved_resp["settings"]["warn_pct"], 60)

            ev = sub.get(timeout=2.0)
            self.assertIsNotNone(ev)
            self.assertEqual(ev["event"], "context.updated")
            self.assertEqual(ev["data"]["settings"]["default_context_limit"], 512000)

            # Direct PUT dispatch through handle() also persists and emits context.updated
            put_res = handle_context_anatomy(
                self.relay,
                self.relay.store.owner_id,
                "PUT",
                "/api/context-anatomy/settings",
                {"warn_pct": 55, "crit_pct": 88},
            )
            self.assertTrue(put_res["ok"])
            self.assertEqual(put_res["settings"]["warn_pct"], 55)
            self.assertEqual(put_res["settings"]["crit_pct"], 88)
            self.assertEqual(put_res["settings"]["default_context_limit"], 512000)
            ev2 = sub.get(timeout=2.0)
            self.assertIsNotNone(ev2)
            self.assertEqual(ev2["event"], "context.updated")

        # Invalid settings return 400
        st, _ = self._http(
            "POST",
            "/api/context-anatomy/settings",
            {"warn_pct": 95, "crit_pct": 80},
            token=self.owner_token,
        )
        self.assertEqual(st, 400)

        # Create a thread, roundtable, and handoff to verify propagation across all anatomy views
        st, raw = self._http(
            "POST",
            "/api/threads",
            {"key": "ctx-settings-thread", "title": "Custom limit thread", "scope": "demo"},
            token=self.owner_token,
        )
        self.assertEqual(st, 200)
        tid = json.loads(raw)["id"]

        st, raw = self._http(
            "POST",
            "/api/roundtables",
            {"topic": "Budget propagation check", "participants": ["backend", "expert"], "key": "rt-ctx-prop"},
            token=self.owner_token,
        )
        self.assertEqual(st, 200)

        # Global custom limit on workspace summary
        st, raw = self._http("GET", "/api/context-anatomy", token=self.owner_token)
        self.assertEqual(st, 200)
        ws = json.loads(raw)
        self.assertEqual(ws["context_limit"], 512000)
        self.assertEqual(ws["limit_source"], "global")
        self.assertEqual(ws["thresholds"], {"warn_pct": 55, "compact_suggest_pct": 65, "crit_pct": 88})
        self.assertEqual(ws["roundtables"][0]["context_limit"], 512000)
        self.assertEqual(ws["roundtables"][0]["limit_source"], "global")

        # Model override with exceeds_model_window=True (256k > gpt-4o 128k) without clamping user setting
        st, raw = self._http("GET", "/api/context-anatomy?model=gpt-4o", token=self.owner_token)
        self.assertEqual(st, 200)
        m_snap = json.loads(raw)
        self.assertEqual(m_snap["context_limit"], 256000)
        self.assertEqual(m_snap["limit_source"], "override")
        self.assertEqual(m_snap["model_max_context"], 128000)
        self.assertTrue(m_snap["exceeds_model_window"])

        # Alias override checked against gateway.json declared context_window (65536 > 32768)
        st, raw = self._http(
            "GET",
            f"/api/context-anatomy?thread_id={tid}&alias=strict-32k",
            token=self.owner_token,
        )
        self.assertEqual(st, 200)
        t_snap = json.loads(raw)
        self.assertEqual(t_snap["scope"], "thread")
        self.assertEqual(t_snap["context_limit"], 65536)
        self.assertEqual(t_snap["limit_source"], "override")
        self.assertEqual(t_snap["model_max_context"], 32768)
        self.assertTrue(t_snap["exceeds_model_window"])
        self.assertEqual(t_snap["thread"]["context_limit"], 65536)
        self.assertEqual(t_snap["thread"]["limit_source"], "override")
        self.assertEqual(t_snap["thread"]["thresholds"]["warn_pct"], 55)

        # POST /api/context-anatomy/analyze inherits saved settings when context_limit is omitted
        st, raw = self._http(
            "POST",
            "/api/context-anatomy/analyze",
            {"model": "gpt-4.1", "chat_tokens": 1000},
            token=self.owner_token,
        )
        self.assertEqual(st, 200)
        an = json.loads(raw)
        self.assertEqual(an["context_limit"], 512000)
        self.assertEqual(an["limit_source"], "global")
        self.assertEqual(an["model_max_context"], 1_047_576)
        self.assertFalse(an["exceeds_model_window"])
        self.assertEqual(an["thresholds"], {"warn_pct": 55, "compact_suggest_pct": 65, "crit_pct": 88})


class ContextSettingsAndBudgetLinkageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / ".relay"
        self.state.mkdir(parents=True, exist_ok=True)

    def test_settings_persistence_validation_and_corrupt_fallback(self):
        self.assertEqual(MAX_CONTEXT_LIMIT, 10_000_000)

        # Missing file returns defaults
        defaults = load_context_settings(self.state)
        self.assertEqual(defaults["default_context_limit"], 200_000)
        self.assertEqual(defaults["model_overrides"], {})
        self.assertEqual(defaults["warn_pct"], 70)
        self.assertEqual(defaults["compact_suggest_pct"], 75)
        self.assertEqual(defaults["crit_pct"], 90)
        self.assertEqual(defaults["roundtable_raw_budget_bytes"], 24576)
        self.assertEqual(defaults["roundtable_total_budget_bytes"], 48000)
        self.assertEqual(defaults["saber_max_history_tokens"], 6000)

        # Max boundary 10M + full custom fields round-trip
        saved = save_context_settings(
            self.state,
            {
                "default_context_limit": 10_000_000,
                "model_overrides": {"claude-sonnet-4": 200_000, "gemini-2.5-pro": 2_000_000},
                "warn_pct": 65,
                "compact_suggest_pct": 70,
                "crit_pct": 95,
                "roundtable_raw_budget_bytes": 4096,
                "roundtable_total_budget_bytes": 524288,
                "saber_max_history_tokens": 128000,
            },
        )
        self.assertTrue((self.state / "context-settings.json").is_file())
        reloaded = load_context_settings(self.state)
        self.assertEqual(saved, reloaded)
        self.assertEqual(reloaded["default_context_limit"], 10_000_000)

        # Partial update preserves other fields
        partial = save_context_settings(self.state, {"default_context_limit": 1024})
        self.assertEqual(partial["default_context_limit"], 1024)
        self.assertEqual(partial["saber_max_history_tokens"], 128000)
        self.assertEqual(partial["model_overrides"]["claude-sonnet-4"], 200_000)

        # Validation failures
        invalid_payloads = [
            {"default_context_limit": 1023},
            {"default_context_limit": 10_000_001},
            {"default_context_limit": True},
            {"warn_pct": 9, "crit_pct": 90},
            {"warn_pct": 91, "crit_pct": 90},
            {"compact_suggest_pct": 5},
            {"compact_suggest_pct": 101},
            {"roundtable_raw_budget_bytes": 4095},
            {"roundtable_raw_budget_bytes": 262145},
            {"roundtable_total_budget_bytes": 8191},
            {"roundtable_total_budget_bytes": 524289},
            {"saber_max_history_tokens": 255},
            {"saber_max_history_tokens": 128001},
            {"model_overrides": {"": 200000}},
            {"model_overrides": {"gpt-4o": 500}},
            {"model_overrides": "not-a-dict"},
        ]
        for bad in invalid_payloads:
            with self.subTest(bad=bad):
                with self.assertRaises(Fault) as ctx:
                    save_context_settings(self.state, bad)
                self.assertEqual(ctx.exception.status, 400)

        # Corrupted JSON gracefully falls back to defaults
        (self.state / "context-settings.json").write_text("{broken json", encoding="utf-8")
        recovered = load_context_settings(self.state)
        self.assertEqual(recovered["default_context_limit"], 200_000)
        self.assertEqual(recovered["saber_max_history_tokens"], 6000)

    def test_known_model_windows_prefix_substring_and_gateway_override(self):
        cases = [
            ("claude-sonnet-4-20250514", 200_000),
            ("anthropic/claude-opus-4-1", 200_000),
            ("opus-4-2025", 200_000),
            ("gpt-4o-2024-11-20", 128_000),
            ("gpt-4.1-mini", 1_047_576),
            ("gpt-5-codex", 400_000),
            ("o3", 200_000),
            ("o4-mini-2025-04-16", 200_000),
            ("gemini-2.5-pro-preview-05-06", 1_048_576),
            ("gemini-2.0-flash", 1_048_576),
            ("gemini-1.5-pro", 1_048_576),
            ("deepseek-reasoner", 128_000),
            ("azure-proxy-claude-sonnet-4", 200_000),
            ("proto3-custom-unknown", None),
        ]
        for model_name, expected in cases:
            with self.subTest(model=model_name):
                self.assertEqual(resolve_model_max_context(model=model_name), expected)

        # gateway.json declared context_window overrides built-in table for that model/alias
        gw_dir = self.state / "model-profiles"
        gw_dir.mkdir(parents=True, exist_ok=True)
        (gw_dir / "gateway.json").write_text(
            json.dumps(
                {
                    "models": {
                        "claude-1m-beta": {
                            "model": "claude-sonnet-4",
                            "context_window": 1_000_000,
                        },
                        "inferred-alias": {
                            "upstreams": [
                                {"name": "u1", "model": "gpt-4.1-2025-04-14"},
                            ]
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        gw_windows = load_gateway_model_windows(self.state)
        self.assertEqual(gw_windows["claude-1m-beta"], 1_000_000)
        self.assertEqual(gw_windows["claude-sonnet-4"], 1_000_000)
        self.assertEqual(resolve_model_max_context(model="claude-sonnet-4", state_dir=self.state), 1_000_000)
        self.assertEqual(resolve_model_max_context(alias="inferred-alias", state_dir=self.state), 1_047_576)

        # Direct handle_settings_get / handle_settings_put check
        g = handle_settings_get(self.state)
        self.assertTrue(g["ok"])
        self.assertEqual(g["model_windows"], KNOWN_MODEL_WINDOWS)
        self.assertEqual(g["gateway_windows"]["claude-1m-beta"], 1_000_000)

        events = []

        class _FakeBus:
            def publish(self, event_type, payload=None, *, owner_only=False):
                events.append((event_type, payload, owner_only))

        p = handle_settings_put(self.state, {"default_context_limit": 300_000}, event_bus=_FakeBus())
        self.assertTrue(p["ok"])
        self.assertEqual(p["settings"]["default_context_limit"], 300_000)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "context.updated")
        self.assertTrue(events[0][2])

    def test_resolution_chain_priority_exceeds_warning_and_custom_thresholds(self):
        # 1. Default when nothing saved
        r_default = resolve_context_limit(state_dir=self.state)
        self.assertEqual(r_default["context_limit"], 200_000)
        self.assertEqual(r_default["limit_source"], "default")
        self.assertIsNone(r_default["model_max_context"])
        self.assertFalse(r_default["exceeds_model_window"])

        # 2. Global saved setting
        save_context_settings(
            self.state,
            {
                "default_context_limit": 500_000,
                "model_overrides": {
                    "gpt-4o": 300_000,
                    "team-alias": 150_000,
                },
                "warn_pct": 40,
                "compact_suggest_pct": 50,
                "crit_pct": 80,
            },
        )
        r_global = resolve_context_limit(state_dir=self.state, model="gemini-2.5-pro")
        self.assertEqual(r_global["context_limit"], 500_000)
        self.assertEqual(r_global["limit_source"], "global")
        self.assertEqual(r_global["model_max_context"], 1_048_576)
        self.assertFalse(r_global["exceeds_model_window"])

        # 3. Override by alias
        r_alias = resolve_context_limit(state_dir=self.state, alias="team-alias")
        self.assertEqual(r_alias["context_limit"], 150_000)
        self.assertEqual(r_alias["limit_source"], "override")

        # 4. Override by model takes precedence over alias and preserves user setting when exceeding real window
        r_model = resolve_context_limit(state_dir=self.state, model="gpt-4o", alias="team-alias")
        self.assertEqual(r_model["context_limit"], 300_000)
        self.assertEqual(r_model["limit_source"], "override")
        self.assertEqual(r_model["model_max_context"], 128_000)
        self.assertTrue(r_model["exceeds_model_window"])

        # 5. Explicit limit beats override and global
        r_explicit = resolve_context_limit(
            state_dir=self.state,
            explicit_limit=400_000,
            model="gpt-4o",
            alias="team-alias",
        )
        self.assertEqual(r_explicit["context_limit"], 400_000)
        self.assertEqual(r_explicit["limit_source"], "explicit")
        self.assertEqual(r_explicit["model_max_context"], 128_000)
        self.assertTrue(r_explicit["exceeds_model_window"])

        # 6. Custom thresholds drive analyze_payload tips & metadata
        # 55% of 100k = 55_000 -> above custom compact_suggest_pct=50, below crit_pct=80
        res_mid = analyze_payload(
            {"context_limit": 100_000, "model": "gpt-4o", "chat_tokens": 55_000},
            state_dir=self.state,
        )
        self.assertEqual(res_mid["thresholds"], {"warn_pct": 40, "compact_suggest_pct": 50, "crit_pct": 80})
        self.assertFalse(res_mid["exceeds_model_window"])
        self.assertTrue(any("compaction threshold 50%" in tip.lower() for tip in res_mid["tips"]))

        # 85% of 100k -> triggers critical threshold tip (80%)
        res_crit = analyze_payload(
            {"context_limit": 100_000, "model": "gpt-4o", "chat_tokens": 85_000},
            state_dir=self.state,
        )
        self.assertTrue(any("critical threshold 80%" in tip.lower() for tip in res_crit["tips"]))

    def test_independent_roundtable_and_saber_budgets_do_not_scale_with_global_1m(self):
        # Raising global default_context_limit to 1M must NOT blindly inflate roundtable or Saber budgets.
        save_context_settings(self.state, {"default_context_limit": 1_000_000})
        raw_b, total_b = resolve_roundtable_budgets(self.state)
        self.assertEqual(raw_b, 24576)
        self.assertEqual(total_b, 48000)
        cfg_default_saber = SaberConfig(state_dir=self.state)
        self.assertEqual(cfg_default_saber.max_history_tokens, 6000)

        # Explicitly customizing roundtable & Saber independent budgets takes effect.
        save_context_settings(
            self.state,
            {
                "roundtable_raw_budget_bytes": 6144,
                "roundtable_total_budget_bytes": 12288,
                "saber_max_history_tokens": 18000,
            },
        )
        raw_b2, total_b2 = resolve_roundtable_budgets(self.state)
        self.assertEqual(raw_b2, 6144)
        self.assertEqual(total_b2, 12288)

        # SaberConfig loads customized saber_max_history_tokens when omitted, respects explicit arg when provided
        cfg_custom_saber = SaberConfig(state_dir=self.state)
        self.assertEqual(cfg_custom_saber.max_history_tokens, 18000)
        cfg_explicit_saber = SaberConfig(state_dir=self.state, max_history_tokens=4096)
        self.assertEqual(cfg_explicit_saber.max_history_tokens, 4096)

        # assemble_layered_prompt_context reads roundtable_total_budget_bytes from state_dir unless overridden
        rt_stub = {"id": "rt-budget", "topic": "Budget test", "round_number": 1, "participants": []}
        layered_from_cfg = assemble_layered_prompt_context(rt_stub, [], [], [], state_dir=self.state)
        self.assertEqual(layered_from_cfg["stats"]["total_budget_bytes"], 12288)
        layered_explicit = assemble_layered_prompt_context(
            rt_stub, [], [], [], total_budget_bytes=20000, state_dir=self.state
        )
        self.assertEqual(layered_explicit["stats"]["total_budget_bytes"], 20000)

        # End-to-end SQLite compaction + build_debate_prompt reads state_dir settings (including inferring from conn)
        rt_state = init(Path(self.tmp.name) / ".rt-relay", seed_demo=True)
        save_context_settings(
            rt_state,
            {
                "roundtable_raw_budget_bytes": 4096,
                "roundtable_total_budget_bytes": 10000,
            },
        )
        relay = Relay(("127.0.0.1", 0), rt_state)
        self.addCleanup(relay.server_close)
        # Create roundtable and append turns totaling ~9 KiB (> 4096 custom raw budget, < 24576 default)
        from desk import roundtable as rt_mod

        created = rt_mod.create_roundtable(
            relay.store,
            relay.store.owner_id,
            {"topic": "Budget compaction test", "participants": ["backend", "expert"], "key": "rt-bud-1"},
        )
        rt_id = created["id"]
        big_chunk = "B" * 3000
        for idx in range(3):
            rt_mod.add_turn(
                relay.store,
                relay.store.owner_id if idx % 2 == 0 else "backend",
                rt_id,
                {"text": f"Turn {idx}: {big_chunk}", "stance": "analysis", "key": f"turn-{idx}"},
            )
        # Notice add_turn calls maybe_compact_turns(conn, rt_id, min_batch_turns=4); calling directly with
        # default raw_budget_bytes=None must infer rt_state from conn and compact at 4096 bytes!
        with closing(relay.store._connect()) as conn:
            comp_rows = conn.execute(
                "SELECT id, source_bytes FROM roundtable_compactions WHERE roundtable_id=?",
                (rt_id,),
            ).fetchall()
            if not comp_rows:
                comp = maybe_compact_turns(conn, rt_id)
                conn.commit()
                self.assertIsNotNone(comp)
                self.assertGreaterEqual(comp["source_bytes"], 3000)
            else:
                # Auto-compaction inside add_turn already honored the inferred 4096-byte raw budget!
                self.assertGreaterEqual(comp_rows[0]["source_bytes"], 3000)

        # build_debate_prompt respects roundtable_total_budget_bytes from store/state without inflating to global 1M
        rt_full = rt_mod.get_roundtable(relay.store, relay.store.owner_id, rt_id)
        from unittest import mock

        with mock.patch(
            "desk.roundtable_compaction.assemble_layered_prompt_context",
            wraps=assemble_layered_prompt_context,
        ) as spy_assemble:
            prompt = build_debate_prompt(
                rt_full,
                actor="backend",
                seat_role="engineer",
                store=relay.store,
                dry_run=True,
                state=rt_state,
            )
            self.assertIn("Budget compaction test", prompt)
            self.assertEqual(spy_assemble.call_count, 1)
            self.assertEqual(spy_assemble.call_args.kwargs.get("total_budget_bytes"), 10000)


if __name__ == "__main__":
    unittest.main()
