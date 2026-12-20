"""Unit and HTTP integration tests for desk.allowances (Full Linked Subscription Allowances Engine)."""
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from desk.admin import init
from desk import allowances
from desk.allowances import AllowancesEngine, parse_rate_limit_headers
from desk.model_usage import UsageLedger, UsageRecord
from desk.server import Relay


class AllowancesUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / ".relay"
        self.state.mkdir()
        self.fake_home = self.root / "fake-home"
        self.fake_home.mkdir()

    def test_parse_rate_limit_headers_across_providers_and_strips_secrets(self):
        now = 1_765_000_000.0
        anthropic_headers = {
            "Authorization": "Bearer should-never-leak-token-value",
            "Set-Cookie": "session=secret-cookie-value",
            "X-User-Email": "private@example.invalid",
            "anthropic-ratelimit-tokens-limit": "100000",
            "anthropic-ratelimit-tokens-remaining": "15000",
            "anthropic-ratelimit-tokens-reset": datetime.fromtimestamp(now + 1800, timezone.utc).isoformat().replace("+00:00", "Z"),
            "anthropic-ratelimit-unified-7d-utilization": "0.42",
            "anthropic-ratelimit-unified-7d-reset": str(int(now + 3 * 86400)),
        }
        wins = parse_rate_limit_headers(anthropic_headers, now_epoch=now)
        self.assertEqual(len(wins), 2)
        by_label = {w["label"]: w for w in wins}
        self.assertEqual(by_label["5h"]["used"], 85000)
        self.assertEqual(by_label["5h"]["limit"], 100000)
        self.assertEqual(by_label["5h"]["unit"], "tokens")
        self.assertEqual(by_label["7d"]["used"], 42.0)
        self.assertEqual(by_label["7d"]["limit"], 100.0)
        self.assertEqual(by_label["7d"]["unit"], "pct")
        serialized = json.dumps(wins)
        self.assertNotIn("should-never-leak", serialized)
        self.assertNotIn("secret-cookie", serialized)
        self.assertNotIn("private@example.invalid", serialized)

        openai_headers = {
            "x-ratelimit-limit-tokens": "200000",
            "x-ratelimit-remaining-tokens": "50000",
            "x-ratelimit-reset-tokens": "2h30m",
            "x-ratelimit-limit-requests": "500",
            "x-ratelimit-remaining-requests": "490",
            "x-ratelimit-reset-requests": "6m0s",
        }
        o_wins = parse_rate_limit_headers(openai_headers, now_epoch=now)
        self.assertEqual(len(o_wins), 1)
        self.assertEqual(o_wins[0]["label"], "5h")
        self.assertEqual(o_wins[0]["used"], 150000)
        self.assertEqual(o_wins[0]["limit"], 200000)
        self.assertAlmostEqual(o_wins[0]["resets_at_epoch"], now + 9000, delta=2)

        retry_only = parse_rate_limit_headers({"Retry-After": "120"}, now_epoch=now)
        self.assertEqual(len(retry_only), 1)
        self.assertEqual(retry_only[0]["used"], 100.0)
        self.assertEqual(retry_only[0]["limit"], 100.0)
        self.assertAlmostEqual(retry_only[0]["resets_at_epoch"], now + 120, delta=1)

    def test_three_layers_probe_ledger_plan_and_pace_math(self):
        now = 1_765_000_000.0
        # Layer 2a: fake local CLI / config dir presence (never reads secrets inside!).
        (self.fake_home / ".codex").mkdir()
        (self.fake_home / ".codex" / "auth.json").write_text('{"access_token":"secret-do-not-read"}', encoding="utf-8")
        (self.fake_home / ".claude").mkdir()

        def fake_which(name):
            return f"/usr/bin/{name}" if name in {"codex", "agy", "hermes"} else None

        # Layer 2b: gateway SQLite usage ledger with entries inside 5h and 7d windows.
        usage_db = self.state / "gateway-usage.sqlite"
        ledger = UsageLedger(usage_db)
        self.addCleanup(ledger.close)
        # Oldest 5h entry is 2.5h ago -> 50% of 5h window elapsed!
        ts_2h30 = datetime.fromtimestamp(now - 9000, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ts_1h = datetime.fromtimestamp(now - 3600, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ts_2d = datetime.fromtimestamp(now - 2 * 86400, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        # Codex: 420k tokens in 5h (84% of 500k plan -> warning, pace +34.0% ahead of 50% elapsed!)
        ledger.record(UsageRecord(
            alias="smart-pool", model="gpt-5-codex", upstream_name="openai-main", protocol="responses",
            agent="codex", status=200, prompt_tokens=200_000, completion_tokens=20_000,
            estimated_cost_usd=1.2, timestamp=ts_2h30,
        ))
        ledger.record(UsageRecord(
            alias="smart-pool", model="gpt-5-codex", upstream_name="openai-main", protocol="responses",
            agent="codex", status=200, prompt_tokens=180_000, completion_tokens=20_000,
            estimated_cost_usd=1.0, timestamp=ts_1h,
        ))
        ledger.record(UsageRecord(
            alias="smart-pool", model="gpt-5-codex", upstream_name="openai-main", protocol="responses",
            agent="codex", status=200, prompt_tokens=500_000, completion_tokens=100_000,
            estimated_cost_usd=3.0, timestamp=ts_2d,
        ))
        # DeepSeek: 100k tokens in 5h (20% of 500k -> ok, behind pace!)
        ledger.record(UsageRecord(
            alias="ds", model="deepseek-chat", upstream_name="deepseek", protocol="chat",
            agent="hermes", status=200, prompt_tokens=80_000, completion_tokens=20_000,
            estimated_cost_usd=0.08, timestamp=ts_2h30,
        ))

        engine = AllowancesEngine(
            self.state,
            home=self.fake_home,
            which=fake_which,
            environ={"DEEPSEEK_API_KEY": "env-only-presence-secret-never-exposed"},
            clock=lambda: now,
        )

        # Layer 3: custom plan windows persisted in .relay/allowances.json
        plan_resp = engine.upsert_plan({
            "id": "codex",
            "limit_5h": 500_000,
            "limit_7d": 5_000_000,
            "unit": "tokens",
            "warning_pct": 80,
            "critical_pct": 95,
        })
        self.assertTrue(plan_resp["ok"])
        self.assertTrue((self.state / "allowances.json").is_file())

        engine.upsert_plan({
            "id": "deepseek",
            "limit_5h": 500_000,
            "unit": "tokens",
        })

        # Layer 1: passive header ingestion for Claude pushing 5h into critical (97% used)
        engine.record_headers(
            "anthropic",
            {
                "anthropic-ratelimit-unified-5h-utilization": "0.97",
                "anthropic-ratelimit-unified-5h-reset": str(int(now + 9000)),
                "Authorization": "Bearer synthetic-never-stored",
            },
            alias="claude-sonnet",
            now=now,
        )

        snap = engine.snapshot(now=now)
        raw_text = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("secret-do-not-read", raw_text)
        self.assertNotIn("env-only-presence-secret", raw_text)
        self.assertNotIn("synthetic-never-stored", raw_text)
        self.assertNotIn(str(self.fake_home), raw_text)

        self.assertIn("updated_at", snap)
        self.assertEqual(snap["summary"]["total_subscriptions"], 16)
        self.assertEqual(snap["summary"]["warning_count"], 1)
        self.assertEqual(snap["summary"]["critical_count"], 1)

        subs = {s["id"]: s for s in snap["subscriptions"]}
        codex = subs["codex"]
        self.assertTrue(codex["detected"])
        self.assertEqual(codex["status"], "warning")
        self.assertEqual(codex["source"], "plan")
        c5h = next(w for w in codex["windows"] if w["label"] == "5h")
        self.assertEqual(c5h["used"], 420_000)
        self.assertEqual(c5h["limit"], 500_000)
        self.assertEqual(c5h["remaining_pct"], 16.0)
        self.assertEqual(c5h["resets_in_s"], 9000)
        self.assertEqual(c5h["pace_delta_pct"], 34.0)  # 84% used - 50% elapsed = +34%
        c7d = next(w for w in codex["windows"] if w["label"] == "7d")
        self.assertEqual(c7d["used"], 1_020_000)
        self.assertTrue(any("warning" in a for a in codex["alerts"]))

        claude = subs["claude"]
        self.assertEqual(claude["status"], "critical")
        self.assertEqual(claude["source"], "header")
        cl5h = next(w for w in claude["windows"] if w["label"] == "5h")
        self.assertEqual(cl5h["remaining_pct"], 3.0)
        self.assertEqual(cl5h["pace_delta_pct"], 47.0)  # 97% used - 50% elapsed
        self.assertTrue(any("critical" in a for a in claude["alerts"]))

        ds = subs["deepseek"]
        self.assertEqual(ds["status"], "ok")
        ds5h = next(w for w in ds["windows"] if w["label"] == "5h")
        self.assertEqual(ds5h["pace_delta_pct"], -30.0)  # 20% used - 50% elapsed

        # Unconfigured detected tool reports unknown honestly
        self.assertTrue(subs["antigravity"]["detected"])
        self.assertEqual(subs["antigravity"]["status"], "unknown")
        self.assertEqual(subs["antigravity"]["source"], "probe")

        # Plan deletion removes custom cap
        del_resp = engine.upsert_plan({"id": "deepseek", "delete": True})
        self.assertTrue(del_resp["deleted"])
        ds_after = {s["id"]: s for s in del_resp["subscriptions"]}["deepseek"]
        self.assertEqual(ds_after["source"], "ledger")


class AllowancesHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = init(Path(self.tmp.name) / ".relay", seed_demo=True)
        self.fake_home = Path(self.tmp.name) / "http-fake-home"
        self.fake_home.mkdir()
        self.relay = Relay(("127.0.0.1", 0), self.state)
        self.relay.allowances = AllowancesEngine(
            self.state,
            home=self.fake_home,
            which=lambda _: None,
            environ={},
        )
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

    def test_allowances_endpoints_owner_only_and_schema(self):
        # /api/me advertises all v2 features cleanly.
        st, raw = self._http("GET", "/api/me", token=self.owner_token)
        self.assertEqual(st, 200)
        features = json.loads(raw)["features"]
        self.assertTrue(features["allowances"])
        self.assertTrue(features["agents"])
        self.assertTrue(features["context_inspector"])
        self.assertTrue(features["realtime_sse"])

        st, raw = self._http("GET", "/api/me", token=self.agent_token)
        self.assertEqual(st, 200)
        agent_features = json.loads(raw)["features"]
        self.assertFalse(agent_features["allowances"])
        self.assertFalse(agent_features["agents"])
        self.assertFalse(agent_features["context_inspector"])
        self.assertTrue(agent_features["realtime_sse"])

        # Auth & role gates
        for method, path, body in (
            ("GET", "/api/allowances", None),
            ("POST", "/api/allowances/refresh", {}),
            ("POST", "/api/allowances/plans", {"id": "codex", "limit_5h": 100000}),
        ):
            self.assertEqual(self._http(method, path, body)[0], 401)
            self.assertEqual(self._http(method, path, body, token=self.agent_token)[0], 403)

        # Wrong methods return 405
        self.assertEqual(self._http("POST", "/api/allowances", {}, token=self.owner_token)[0], 405)
        self.assertEqual(self._http("GET", "/api/allowances/refresh", token=self.owner_token)[0], 405)
        self.assertEqual(self._http("GET", "/api/allowances/plans", token=self.owner_token)[0], 405)

        # Configure plan & refresh via HTTP
        st, raw = self._http(
            "POST",
            "/api/allowances/plans",
            {"id": "codex", "limit_5h": 250000, "limit_7d": 2500000, "warning_pct": 75, "critical_pct": 90},
            token=self.owner_token,
        )
        self.assertEqual(st, 200)
        saved = json.loads(raw)
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["plan"]["warning_pct"], 75)

        # Passive header helper writes through to state and appears on GET /api/allowances
        allowances.record_headers(
            "openai",
            {"x-ratelimit-limit-tokens": "250000", "x-ratelimit-remaining-tokens": "50000", "x-ratelimit-reset-tokens": "1h"},
            state=self.state,
        )
        st, raw = self._http("POST", "/api/allowances/refresh", {}, token=self.owner_token)
        self.assertEqual(st, 200)
        refreshed = json.loads(raw)
        subs = {s["id"]: s for s in refreshed["subscriptions"]}
        self.assertEqual(subs["codex"]["source"], "header")
        self.assertEqual(subs["codex"]["status"], "warning")  # 80% used >= 75% custom warning

        # Validation rejects bad thresholds & private material
        self.assertEqual(
            self._http("POST", "/api/allowances/plans", {"id": "codex", "limit_5h": 100, "warning_pct": 95, "critical_pct": 80}, token=self.owner_token)[0],
            400,
        )
        self.assertEqual(
            self._http("POST", "/api/allowances/plans", {"id": "custom1", "name": "Bearer secret-token-123456", "limit_5h": 100}, token=self.owner_token)[0],
            400,
        )


if __name__ == "__main__":
    unittest.main()
