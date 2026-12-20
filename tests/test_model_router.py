"""Unit tests for Magpie-parity ModelRouter and SQLite UsageLedger."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import random
import tempfile
import unittest

from desk.model_router import (
    ModelRouter,
    RoutePausedError,
    RoutePool,
    UpstreamTarget,
    parse_retry_after,
    synthesize_auto_pools,
)
from desk.model_usage import UsageLedger, UsageRecord, estimate_cost_usd


def make_target(
    name,
    model="claude-sonnet-4",
    base=None,
    protocols=("chat",),
    **kwargs,
):
    return UpstreamTarget(
        name=name,
        model=model,
        base=base or f"https://{name}.example/v1",
        key=f"key-{name}",
        protocols=tuple(protocols),
        **kwargs,
    )


class ModelRouterTests(unittest.TestCase):
    def test_routing_strategies_order_rotate_weight_least_used(self):
        u0 = make_target("u0", weight=1.0)
        u1 = make_target("u1", weight=9.0)
        u2 = make_target("u2", weight=1.0)

        # order
        r_order = ModelRouter({"p": RoutePool("p", (u0, u1, u2), strategy="order")}, auto_pools=False)
        self.assertEqual([i for i, _ in r_order.select_upstreams("p")], [0, 1, 2])

        # rotate
        r_rot = ModelRouter({"p": RoutePool("p", (u0, u1, u2), strategy="rotate")}, auto_pools=False)
        firsts = [r_rot.select_upstreams("p")[0][0] for _ in range(4)]
        self.assertEqual(firsts, [0, 1, 2, 0])

        # weight (seeded deterministic check that heavy weight wins overwhelmingly)
        r_wt = ModelRouter(
            {"p": RoutePool("p", (u0, u1), strategy="weight")},
            auto_pools=False,
            rng=random.Random(42),
        )
        picks = [r_wt.select_upstreams("p")[0][0] for _ in range(100)]
        self.assertGreater(picks.count(1), 70)
        self.assertGreater(picks.count(0), 2)

        # least_used
        r_lu = ModelRouter({"p": RoutePool("p", (u0, u1, u2), strategy="least_used")}, auto_pools=False)
        r_lu.acquire("p", 0)
        r_lu.acquire("p", 0)
        r_lu.acquire("p", 1)
        self.assertEqual([i for i, _ in r_lu.select_upstreams("p")], [2, 1, 0])
        r_lu.release("p", 0)
        r_lu.release("p", 0)
        # Active counts now: u0=0 (total 2), u1=1 (total 1), u2=0 (total 0) -> u2, u0, u1
        self.assertEqual([i for i, _ in r_lu.select_upstreams("p")], [2, 0, 1])

    def test_routing_strategies_fastest_cheapest_fit_drain_smart(self):
        # fastest (EWMA TTFT + TPS)
        u_slow = make_target("slow")
        u_fast = make_target("fast")
        r_fast = ModelRouter({"p": RoutePool("p", (u_slow, u_fast), strategy="fastest")}, auto_pools=False)
        r_fast.record_metrics("p", 0, ttft_ms=900.0, tps=12.0, latency_ms=2000.0)
        r_fast.record_metrics("p", 1, ttft_ms=60.0, tps=95.0, latency_ms=300.0)
        self.assertEqual([i for i, _ in r_fast.select_upstreams("p")], [1, 0])

        # cheapest
        u_exp = make_target("exp", input_cost_per_mtok=15.0, output_cost_per_mtok=75.0)
        u_cheap = make_target("cheap", input_cost_per_mtok=0.5, output_cost_per_mtok=1.5)
        u_unpriced = make_target("unpriced")
        r_ch = ModelRouter({"p": RoutePool("p", (u_exp, u_unpriced, u_cheap), strategy="cheapest")}, auto_pools=False)
        self.assertEqual([i for i, _ in r_ch.select_upstreams("p")], [2, 0, 1])

        # fit (context window)
        u_small = make_target("small", context_window=4096)
        u_med = make_target("med", context_window=32000)
        u_huge = make_target("huge", context_window=200000)
        r_fit = ModelRouter({"p": RoutePool("p", (u_huge, u_small, u_med), strategy="fit")}, auto_pools=False)
        short_req = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 100}
        self.assertEqual(r_fit.select_upstreams("p", short_req)[0][1].name, "small")
        medium_req = {"messages": [{"role": "user", "content": "x" * 20000}], "max_tokens": 500}
        self.assertEqual(r_fit.select_upstreams("p", medium_req)[0][1].name, "med")
        huge_req = {"messages": [{"role": "user", "content": "x" * 200000}], "max_tokens": 500}
        self.assertEqual(r_fit.select_upstreams("p", huge_req)[0][1].name, "huge")

        # drain (draining + quota_limit + soonest reset_at)
        now_dt = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
        u_draining = make_target("draining", draining=True)
        u_later = make_target("later", quota_limit=10, quota_reset_at=(now_dt + timedelta(hours=5)).timestamp())
        u_sooner = make_target("sooner", quota_limit=10, quota_reset_at=(now_dt + timedelta(minutes=20)).timestamp())
        r_drain = ModelRouter(
            {"p": RoutePool("p", (u_draining, u_later, u_sooner), strategy="drain")},
            auto_pools=False,
            wall_clock=lambda: now_dt,
        )
        self.assertEqual([t.name for _, t in r_drain.select_upstreams("p")], ["sooner", "later", "draining"])
        # Exhaust sooner's quota -> later takes over.
        for _ in range(10):
            r_drain.acquire("p", 2)
            r_drain.release("p", 2)
        self.assertEqual(r_drain.select_upstreams("p")[0][1].name, "later")

        # smart (composite)
        u_bad = make_target("bad", context_window=100, input_cost_per_mtok=20.0, output_cost_per_mtok=60.0, weight=1.0)
        u_good = make_target("good", context_window=64000, input_cost_per_mtok=1.0, output_cost_per_mtok=3.0, weight=3.0)
        r_smart = ModelRouter({"p": RoutePool("p", (u_bad, u_good), strategy="smart")}, auto_pools=False)
        r_smart.record_metrics("p", 0, ttft_ms=1000.0, tps=10.0)
        r_smart.record_metrics("p", 1, ttft_ms=80.0, tps=80.0)
        self.assertEqual(r_smart.select_upstreams("p", medium_req)[0][1].name, "good")

    def test_session_affinity_stays_modes(self):
        u0, u1 = make_target("u0"), make_target("u1")
        payload_t1 = {"messages": [{"role": "user", "content": "hello session"}]}
        payload_t1_tool = {
            "messages": [
                {"role": "user", "content": "hello session"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            ]
        }
        payload_t2 = {
            "messages": [
                {"role": "user", "content": "hello session"},
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "second turn"},
            ]
        }

        # off: rotate ignores session header
        r_off = ModelRouter({"p": RoutePool("p", (u0, u1), strategy="rotate", stays="off")}, auto_pools=False)
        hdrs = {"X-Avalon-Session": "sess-alpha"}
        c1 = r_off.select_upstreams("p", payload_t1, hdrs)[0][0]
        r_off.record_success("p", c1, payload=payload_t1, headers=hdrs)
        c2 = r_off.select_upstreams("p", payload_t1, hdrs)[0][0]
        self.assertNotEqual(c1, c2)

        # auto: pins when explicit session header present
        r_auto = ModelRouter({"p": RoutePool("p", (u0, u1), strategy="rotate", stays="auto")}, auto_pools=False)
        c1 = r_auto.select_upstreams("p", payload_t1, hdrs)[0][0]
        r_auto.record_success("p", c1, payload=payload_t1, headers=hdrs)
        c2 = r_auto.select_upstreams("p", payload_t2, hdrs)[0][0]
        self.assertEqual(c1, c2)

        # session: pins via conversation fingerprint, fails over when pinned cools down
        r_sess = ModelRouter({"p": RoutePool("p", (u0, u1), strategy="rotate", stays="session")}, auto_pools=False)
        c1 = r_sess.select_upstreams("p", payload_t1)[0][0]
        r_sess.record_success("p", c1, payload=payload_t1)
        self.assertEqual(r_sess.select_upstreams("p", payload_t2)[0][0], c1)
        r_sess.mark_cooldown("p", c1, retry_after_seconds=60)
        self.assertEqual(r_sess.select_upstreams("p", payload_t2)[0][0], 1 - c1)

        # turn: sticks within tool continuation, rotates on next user turn
        r_turn = ModelRouter({"p": RoutePool("p", (u0, u1), strategy="rotate", stays="turn")}, auto_pools=False)
        c1 = r_turn.select_upstreams("p", payload_t1)[0][0]
        r_turn.record_success("p", c1, payload=payload_t1)
        self.assertEqual(r_turn.select_upstreams("p", payload_t1_tool)[0][0], c1)
        c_next = r_turn.select_upstreams("p", payload_t2)[0][0]
        self.assertEqual(c_next, 1 - c1)

        # strict: refuses to switch away from pinned upstream even during cooldown
        r_strict = ModelRouter({"p": RoutePool("p", (u0, u1), strategy="order", stays="strict")}, auto_pools=False)
        strict_first = r_strict.select_upstreams("p", payload_t1, hdrs)
        self.assertEqual([i for i, _ in strict_first], [0])
        r_strict.mark_cooldown("p", 0, retry_after_seconds=60)
        strict_second = r_strict.select_upstreams("p", payload_t2, hdrs)
        self.assertEqual([i for i, _ in strict_second], [0])

    def test_retry_after_header_parsing_and_manual_unrest(self):
        now_dt = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_retry_after({"Retry-After": "45"}, 60, now_wall=now_dt), 45.0)
        self.assertEqual(parse_retry_after({"retry-after-ms": "2500"}, 60, now_wall=now_dt), 2.5)
        self.assertEqual(parse_retry_after({"x-ratelimit-reset-requests": "2m30s"}, 60, now_wall=now_dt), 150.0)
        self.assertEqual(parse_retry_after({"x-ratelimit-reset-tokens": "500ms"}, 60, now_wall=now_dt), 0.5)
        self.assertEqual(
            parse_retry_after({"anthropic-ratelimit-requests-reset": "2026-12-03T12:02:00Z"}, 60, now_wall=now_dt),
            120.0,
        )
        self.assertEqual(
            parse_retry_after({"Retry-After": "Thu, 03 Dec 2026 12:01:30 GMT"}, 60, now_wall=now_dt),
            90.0,
        )
        self.assertEqual(parse_retry_after({}, 33, now_wall=now_dt), 33.0)

        t_now = [1000.0]
        u0, u1 = make_target("u0"), make_target("u1")
        router = ModelRouter(
            {"a": RoutePool("a", (u0, u1), cooldown_seconds=30), "b": RoutePool("b", (u0,), cooldown_seconds=30)},
            auto_pools=False,
            clock=lambda: t_now[0],
            wall_clock=lambda: now_dt,
        )
        delay = router.mark_cooldown("a", 0, headers={"Retry-After": "120"})
        self.assertEqual(delay, 120.0)
        router.mark_cooldown("b", 0, retry_after_seconds=45)
        routes_snap, _ = router.status_snapshot()
        self.assertFalse(routes_snap["a"]["upstreams"][0]["healthy"])
        self.assertEqual(routes_snap["a"]["upstreams"][0]["cooldown_remaining_s"], 120.0)

        self.assertEqual(router.unrest("a", 0), 1)
        routes_snap, _ = router.status_snapshot()
        self.assertTrue(routes_snap["a"]["upstreams"][0]["healthy"])
        self.assertFalse(routes_snap["b"]["upstreams"][0]["healthy"])
        self.assertEqual(router.unrest_all(), 1)
        routes_snap, _ = router.status_snapshot()
        self.assertTrue(routes_snap["b"]["upstreams"][0]["healthy"])

    def test_conditional_routing_rules(self):
        pools = {
            "default": RoutePool("default", (make_target("std", model="m-std"),)),
            "longctx": RoutePool("longctx", (make_target("big", model="m-big"),)),
            "vision": RoutePool("vision", (make_target("vis", model="m-vis"),)),
            "compact": RoutePool("compact", (make_target("cmp", model="m-cmp"),)),
            "codex-route": RoutePool("codex-route", (make_target("cdx", model="m-cdx"),)),
        }
        rules = [
            {"name": "images", "when": {"has_images": True}, "to": "vision"},
            {"name": "compacting", "when": {"compacting": True}, "to": "compact"},
            {"name": "big-prompt", "when": {"min_tokens": 5000}, "to": "longctx"},
            {"name": "codex-agent", "when": {"agent": "codex*"}, "to": "codex-route"},
            {
                "name": "night-pause",
                "when": {"time_window": {"start": "22:00", "end": "06:00", "tz_offset_hours": 0}},
                "action": "pause",
            },
        ]
        clock_wall = [datetime(2026, 12, 3, 14, 0, 0, tzinfo=timezone.utc)]
        router = ModelRouter(pools, rules=rules, auto_pools=False, wall_clock=lambda: clock_wall[0])

        # Image request -> vision
        img_payload = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}]}
        self.assertEqual(router.evaluate_rules("default", img_payload)[0], "vision")

        # Compacting request -> compact
        cmp_payload = {"messages": [{"role": "user", "content": "Please compact the conversation for handoff"}]}
        self.assertEqual(router.evaluate_rules("default", cmp_payload)[0], "compact")

        # Long token request -> longctx
        long_payload = {"messages": [{"role": "user", "content": "w" * 24000}]}
        self.assertEqual(router.evaluate_rules("default", long_payload)[0], "longctx")

        # Agent header -> codex-route
        plain = {"messages": [{"role": "user", "content": "hello"}]}
        self.assertEqual(router.evaluate_rules("default", plain, {"X-Avalon-Agent": "codex-cli"})[0], "codex-route")

        # Plain daytime request stays on default
        self.assertEqual(router.evaluate_rules("default", plain, {"X-Avalon-Agent": "hermes"})[0], "default")

        # Overnight window triggers pause
        clock_wall[0] = datetime(2026, 12, 3, 23, 30, 0, tzinfo=timezone.utc)
        with self.assertRaises(RoutePausedError):
            router.evaluate_rules("default", plain, {"X-Avalon-Agent": "hermes"})

    def test_auto_synthesized_model_pools(self):
        pools = {
            "provider-a": RoutePool("provider-a", (make_target("a", model="anthropic/claude-sonnet-4", base="https://a.example/v1"),)),
            "provider-b": RoutePool("provider-b", (make_target("b", model="claude-sonnet-4", base="https://b.example/v1"),)),
            "unique-only": RoutePool("unique-only", (make_target("u", model="o3-mini", base="https://u.example/v1"),)),
        }
        auto = synthesize_auto_pools(pools, strategy="smart")
        self.assertEqual(list(auto.keys()), ["auto/claude-sonnet-4"])
        self.assertTrue(auto["auto/claude-sonnet-4"].auto_synthesized)
        self.assertEqual(len(auto["auto/claude-sonnet-4"].upstreams), 2)
        self.assertNotIn("auto/o3-mini", auto)

    def test_paused_route_rejects_direct_and_redirected_traffic(self):
        pools = {
            "source": RoutePool("source", (make_target("a"),)),
            "paused": RoutePool("paused", (make_target("b"),), paused=True),
        }
        router = ModelRouter(pools, rules=[
            {"alias": "source", "to": "paused"},
            {"alias": "paused", "to": "source"},
        ])
        for alias in ("source", "paused"):
            with self.subTest(alias=alias), self.assertRaises(RoutePausedError):
                router.evaluate_rules(alias, {})
        with self.assertRaises(RoutePausedError):
            router.select_upstreams("paused")

    def test_auto_pools_rebuilt_from_active_routes_on_pause_and_resume(self):
        auto = "auto/claude-sonnet-4"
        for names in (("a", "b"), ("a", "b", "c")):
            pools = {name: RoutePool(name, (make_target(name),)) for name in names}
            for phase in ("initial", "paused", "resumed"):
                with self.subTest(names=names, phase=phase):
                    pools["b"].paused = phase == "paused"
                    router = ModelRouter(pools, auto_pool_strategy="order")
                    routes, _ = router.status_snapshot()
                    self.assertEqual(routes["b"]["paused"], phase == "paused")
                    expected = [name for name in names if phase != "paused" or name != "b"]
                    if len(expected) < 2:
                        self.assertNotIn(auto, routes)
                    else:
                        self.assertEqual([t.name for _, t in router.select_upstreams(auto)], expected)

    def test_sqlite_usage_ledger_memory_file_and_concurrency(self):
        # Cost estimator with cached token discount
        cost = estimate_cost_usd(
            1_000_000, 500_000, cached_tokens=400_000,
            input_cost_per_mtok=3.0, output_cost_per_mtok=15.0, cached_cost_per_mtok=0.3,
        )
        # (600k * 3.0 + 400k * 0.3 + 500k * 15.0) / 1e6 = 1.8 + 0.12 + 7.5 = 9.42
        self.assertAlmostEqual(cost, 9.42, places=6)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.sqlite3"
            ledger = UsageLedger(db_path)
            self.addCleanup(ledger.close)

            def write_item(i):
                ledger.record(UsageRecord(
                    alias="smart" if i % 2 == 0 else "fast",
                    model="m-alpha",
                    upstream_name=f"up-{i % 2}",
                    protocol="chat",
                    agent="codex" if i % 2 == 0 else "claude",
                    status=200 if i < 9 else 502,
                    prompt_tokens=100,
                    completion_tokens=50,
                    cached_tokens=20,
                    estimated_cost_usd=0.001,
                    ttft_ms=120.0,
                    tps=40.0,
                    latency_ms=600.0,
                    failover_hops=1 if i == 0 else 0,
                    roundtable_id="rt-42" if i == 0 else "",
                    handoff_id="ho-7" if i == 0 else "",
                ))

            with ThreadPoolExecutor(4) as pool:
                list(pool.map(write_item, range(10)))

            rep = ledger.report(limit=5)
            self.assertEqual(rep["usage_summary"]["total_requests"], 10)
            self.assertEqual(rep["usage_summary"]["succeeded"], 9)
            self.assertEqual(rep["usage_summary"]["failed"], 1)
            self.assertEqual(rep["usage_summary"]["prompt_tokens"], 1000)
            self.assertEqual(rep["usage_summary"]["completion_tokens"], 500)
            self.assertEqual(rep["usage_summary"]["cached_tokens"], 200)
            self.assertAlmostEqual(rep["usage_summary"]["estimated_cost_usd"], 0.01, places=5)
            self.assertEqual(len(rep["recent"]), 5)
            self.assertIn("smart", rep["by_alias"])
            self.assertIn("codex", rep["by_agent"])
            self.assertIn("m-alpha", rep["by_model"])
            all_rows = ledger.recent(limit=50)
            tagged = [r for r in all_rows if r["roundtable_id"] == "rt-42"]
            self.assertEqual(len(tagged), 1)
            self.assertEqual(tagged[0]["handoff_id"], "ho-7")
            self.assertEqual(tagged[0]["failover_hops"], 1)


if __name__ == "__main__":
    unittest.main()
