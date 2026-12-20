"""Exercise the production HTTP reload path with synthetic sockets and an isolated profile."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from email.message import Message
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from desk import model_gateway as mg
from desk.model_plugins import AgentBudgetPlugin, PluginContext, PluginError


RELOAD = "/v1/gateway/reload"


def context(alias="chat", agent="alice"):
    return PluginContext("chat", alias, alias=alias, agent=agent)


class GatewayReloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = Path(tmp.name) / "model-profiles"
        self.profile.mkdir()
        self.master = "synthetic-master-" + "x" * 20
        self.config = {
            "models": {"chat": {"model": "demo", "base_url": "http://127.0.0.1:11434/v1", "protocols": ["chat"]}},
            "plugins": [{"type": "rate_limit", "rpm": 10}, {"type": "agent_budget", "default_rpm": 10}],
            "usage_db": str(Path(tmp.name) / "usage.db"),
        }
        self.server = SimpleNamespace(gateway=self.build())
        self.addCleanup(lambda: self.server.gateway.close())
        self.builder = Mock(side_effect=self.build)
        self.reloader = mg._GatewayReloader(self.server, self.builder)
        opener = patch("desk.model_gateway.request.build_opener")
        self.open = opener.start().return_value.open
        self.addCleanup(opener.stop)
        self.open.side_effect = AssertionError("unexpected upstream request")

    def build(self):
        return mg.Gateway(self.config, {"RELAYDESK_MODEL_KEY": self.master}, profile_dir=self.profile)

    def exchange(self, path=RELOAD, *, method="POST", data=None, key=None):
        body = json.dumps(data or {}).encode() if method == "POST" else b""
        headers = (
            f"{method} {path} HTTP/1.0\r\nAuthorization: Bearer {key or self.master}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
        )
        source = io.BytesIO(headers.encode() + body)
        out = bytearray()
        sock = SimpleNamespace(makefile=lambda *a: source, settimeout=lambda *a: None, sendall=out.extend)
        mg.Handler(sock, ("127.0.0.1", 1), self.server)
        head, data = bytes(out).split(b"\r\n\r\n", 1)
        return int(head.split()[1]), data

    def test_busy_stream_finishes_and_is_counted_before_retry(self):
        old = self.server.gateway
        _, key = old.key_store.create_key(label="test", agent_id="alice", daily_token_limit=8)
        self.assertEqual(self.exchange(key=key)[0], 403)
        entered, release = threading.Event(), threading.Event()

        class Stream(io.BytesIO):
            def read1(self, size):
                if self.tell():
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("stream stalled")
                return super().read1(size)

        stream = Stream(b'data: {"usage":{"prompt_tokens":5,"completion_tokens":3}}\n\ndata: [DONE]\n\n')
        stream.headers = Message()
        stream.headers["Content-Type"] = "text/event-stream"
        self.open.side_effect = None
        self.open.return_value = stream
        data = {"model": "chat", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        with ThreadPoolExecutor(2) as pool:
            serving = pool.submit(self.exchange, "/v1/chat/completions", data=data, key=key)
            try:
                self.assertTrue(entered.wait(3))
                status, body = pool.submit(self.exchange).result(timeout=2)
                self.assertEqual(status, 409)
                self.assertIn(b"retry", body)
                self.builder.assert_not_called()
                self.assertIs(self.server.gateway, old)
            finally:
                release.set()
            self.assertEqual(serving.result(timeout=2)[0], 200)
        self.assertEqual(self.exchange()[0], 200)
        fresh = self.server.gateway
        self.assertIsNot(fresh, old)
        self.assertEqual(fresh.usage_ledger.summary()["total_requests"], 1)
        self.assertEqual(fresh.plugins[1].status()["daily_tokens_used"], {"alice": 8})
        self.assertEqual(self.exchange("/v1/chat/completions", data=data, key=key)[0], 429)
        self.open.assert_called_once()

    def test_request_started_while_loading_retains_old_gateway(self):
        old = self.server.gateway
        loading, finish = threading.Event(), threading.Event()
        candidate = self.build()
        self.addCleanup(candidate.close)

        def build_slowly():
            loading.set()
            self.assertTrue(finish.wait(5))
            return candidate

        self.builder.side_effect = build_slowly
        with ThreadPoolExecutor(2) as pool:
            update = pool.submit(self.exchange)
            try:
                self.assertTrue(loading.wait(3))
                self.assertEqual(pool.submit(self.exchange).result(timeout=2)[0], 409)
                read = pool.submit(self.exchange, "/v1/models", method="GET")
                self.assertEqual(read.result(timeout=2)[0], 200)
                with self.server.gateway_request():
                    finish.set()
                    self.assertEqual(update.result(timeout=2)[0], 409)
            finally:
                finish.set()
        self.assertIs(self.server.gateway, old)
        self.assertTrue(candidate._closed)
        self.assertEqual(self.exchange("/v1/gateway/status", method="GET")[0], 200)

    def test_updated_limits_use_prior_counts_including_repeated_plugin_types(self):
        self.config["plugins"].append({"type": "rate_limit", "rpm": 4})
        self.assertEqual(self.exchange()[0], 200)
        first, budget, second = self.server.gateway.plugins
        first.before_upstream(context(), {}, {})
        budget.before_upstream(context(), {}, {})
        budget.on_usage(context(agent="bob"), {"prompt_tokens": 5, "completion_tokens": 3})
        self.config["plugins"] = [
            {"type": "agent_budget", "default_daily_tokens": 8, "default_rpm": 1},
            "usage_metrics", {"type": "rate_limit", "rpm": 1}, {"type": "rate_limit", "rpm": 1},
        ]
        self.assertEqual(self.exchange()[0], 200)
        new_budget, _, first, second = self.server.gateway.plugins
        with self.assertRaisesRegex(PluginError, "daily token"):
            new_budget.before_upstream(context(agent="bob"), {}, {})
        with self.assertRaisesRegex(PluginError, "rate limit"):
            new_budget.before_upstream(context(), {}, {})
        with self.assertRaisesRegex(PluginError, "rate_limit"):
            first.before_upstream(context(), {}, {})
        second.before_upstream(context(), {}, {})
        self.config["plugins"] = [{"type": "rate_limit", "rpm": 2}]
        self.assertEqual(self.exchange()[0], 200)
        limiter, = self.server.gateway.plugins
        limiter.before_upstream(context(), {}, {})
        with self.assertRaises(PluginError):
            limiter.before_upstream(context(), {}, {})

    def test_duplicate_limiters_count_failover_once_each_then_retain_limits_on_reload(self):
        target = self.config["models"]["chat"]
        self.config["models"]["chat"] = {"upstreams": [
            target, dict(target, base_url="http://127.0.0.1:11435/v1"),
        ]}
        self.config["plugins"] = [
            {"type": "rate_limit", "rpm": 10}, {"type": "agent_budget", "default_rpm": 10},
            {"type": "rate_limit", "rpm": 1}, {"type": "agent_budget", "default_rpm": 1},
        ]
        self.assertEqual(self.exchange()[0], 200)
        reply = io.BytesIO(b'data: {"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\ndata: [DONE]\n\n')
        reply.headers = Message()
        reply.headers["Content-Type"] = "text/event-stream"
        self.open.side_effect = [HTTPError("http://127.0.0.1/", 503, "offline", Message(), io.BytesIO()), reply]
        payload = {"model": "chat", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        path = "/v1/chat/completions"
        self.assertEqual(self.exchange(path, data=payload)[0], 200)
        self.assertEqual(self.open.call_count, 2)
        for call in self.open.call_args_list:
            request = call.args[0]
            self.assertEqual(json.loads(request.data), payload | {"model": "demo"})
            self.assertFalse(any("counted" in k.lower() for k, _ in request.header_items()))

        self.assertEqual(self.exchange()[0], 200)
        first, budget, second, strict = self.server.gateway.plugins
        for limiter in (first, second):
            self.assertEqual(len(limiter._windows["chat"]), 1)
        for limiter in (budget, strict):
            self.assertEqual(len(limiter._windows["unknown"]), 1)
            self.assertEqual(limiter.status()["daily_tokens_used"], {"unknown": 5})
        status, message = self.exchange(path, data=payload)
        self.assertEqual(status, 429)
        self.assertIn(b"gateway rate_limit", message)
        self.config["plugins"][2]["rpm"] = 10
        self.assertEqual(self.exchange()[0], 200)
        status, message = self.exchange(path, data=payload)
        self.assertEqual(status, 429)
        self.assertIn(b"agent unknown", message)
        self.assertEqual(self.open.call_count, 2)

    def test_duplicate_agent_budgets_track_partial_usage_and_key_counts_independently(self):
        self.config["plugins"] = [{"type": "agent_budget", "default_daily_tokens": n} for n in (10, 5)]
        self.assertEqual(self.exchange()[0], 200)
        ctx = context()
        ctx.metadata.update(authenticated_key_id="key-a", key_rpm_limit=1)
        initial = asdict(ctx)
        for plugin in self.server.gateway.plugins:
            plugin.before_upstream(ctx, {}, {})
            plugin.before_upstream(ctx, {}, {})
            plugin.after_response(ctx, {"usage": {"prompt_tokens": 3}})
        for plugin in self.server.gateway.plugins:
            for _ in range(2):
                plugin.on_usage(ctx, {"prompt_tokens": 3, "completion_tokens": 2})
        self.assertEqual(asdict(ctx), initial)
        self.assertEqual(self.exchange()[0], 200)
        first, strict = self.server.gateway.plugins
        for plugin in (first, strict):
            self.assertEqual(plugin.status()["daily_tokens_used"], {"alice": 5})
            self.assertEqual(plugin._key_daily_tokens, {"key-a": 5})
            self.assertEqual(len(plugin._key_windows["key-a"]), 1)
        first.before_upstream(context(), {}, {})
        with self.assertRaisesRegex(PluginError, "daily token"):
            strict.before_upstream(context(), {}, {})

    def test_plugin_key_limits_survive_while_removed_route_windows_are_dropped(self):
        def keyed(agent, key):
            ctx = context(agent=agent)
            ctx.metadata.update(authenticated_key_id=key, key_rpm_limit=1, key_daily_token_limit=4)
            return ctx

        self.config["models"]["extra"] = self.config["models"]["chat"]
        self.reloader.reload()
        limiter, budget = self.server.gateway.plugins
        limiter.before_upstream(context("extra"), {}, {})
        budget.before_upstream(keyed("alice", "key-1"), {}, {})
        budget.on_usage(keyed("bob", "key-2"), {"prompt_tokens": 4})
        del self.config["models"]["extra"]
        self.reloader.reload()
        limiter, budget = self.server.gateway.plugins
        self.assertNotIn("extra", limiter._windows)
        with self.assertRaisesRegex(PluginError, r"rate limit \(1 rpm\)"):
            budget.before_upstream(keyed("alice", "key-1"), {}, {})
        with self.assertRaisesRegex(PluginError, "key daily token"):
            budget.before_upstream(keyed("bob", "key-2"), {}, {})
        budget.before_upstream(keyed("alice", "key-3"), {}, {})

    def test_privacy_keeps_seed_without_copying_request_mappings(self):
        self.config["plugins"] = [{"type": "privacy_guard", "mode": "mask"}]
        self.reloader.reload()
        secret = "sk-" + "synthetic" * 4
        payload = {"messages": [{"role": "user", "content": secret}]}
        old = self.server.gateway.plugins[0]
        _, masked = old.before_upstream(context(), {}, payload)
        self.assertNotIn(secret, json.dumps(masked))
        self.reloader.reload()
        fresh = self.server.gateway.plugins[0]
        self.assertIsNot(fresh, old)
        self.assertEqual(fresh.after_response(context(), masked), masked)
        ctx = context()
        _, repeated = fresh.before_upstream(ctx, {}, payload)
        self.assertEqual(repeated, masked)
        self.assertEqual(fresh.after_response(ctx, repeated), payload)

    def test_utc_day_rollover_does_not_reset_rolling_minute(self):
        limiter, budget = self.server.gateway.plugins
        with patch("desk.model_plugins.time.monotonic", return_value=100.0):
            limiter.before_upstream(context(), {}, {})
            budget.before_upstream(context(), {}, {})
            budget.on_usage(context(), {"prompt_tokens": 10})
        self.config["plugins"] = [
            {"type": "rate_limit", "rpm": 1},
            {"type": "agent_budget", "default_rpm": 1, "default_daily_tokens": 10},
        ]
        with patch.object(AgentBudgetPlugin, "_utc_day", return_value="2099-01-02"):
            with patch("desk.model_plugins.time.monotonic", return_value=159.0):
                self.reloader.reload()
                limiter, budget = self.server.gateway.plugins
                self.assertEqual(budget.status()["daily_tokens_used"], {})
                for plugin in (limiter, budget):
                    with self.assertRaises(PluginError):
                        plugin.before_upstream(context(), {}, {})
            with patch("desk.model_plugins.time.monotonic", return_value=160.0):
                self.reloader.reload()
                for plugin in self.server.gateway.plugins:
                    plugin.before_upstream(context(), {}, {})

    def test_bad_configuration_disposes_candidate_and_does_not_reset_active_budget(self):
        old = self.server.gateway
        old.plugins[1].on_usage(context(), {"prompt_tokens": 6})
        self.config["plugins"] = ["usage_metrics", {"type": "rate_limit", "rpm": 0}]
        resource = Mock()
        with patch.dict("desk.model_plugins.BUILTIN_PLUGINS", {"usage_metrics": lambda _: resource}):
            self.assertEqual(self.exchange()[0], 400)
        resource.close.assert_called_once()
        self.assertIs(self.server.gateway, old)
        self.config["plugins"] = ["agent_budget"]
        self.assertEqual(self.exchange()[0], 200)
        self.assertEqual(self.server.gateway.plugins[0].status()["daily_tokens_used"], {"alice": 6})

    def test_signal_retries_after_idle_without_another_signal(self):
        trigger, stopping = threading.Event(), threading.Event()
        busy, reloaded = threading.Event(), threading.Event()

        def attempt():
            try:
                self.reloader.reload()
            except mg._ReloadBusy:
                busy.set()
                raise
            reloaded.set()

        watcher = threading.Thread(
            target=mg._watch_reloads, args=(SimpleNamespace(reload=attempt), trigger, stopping), daemon=True
        )
        watcher.start()
        try:
            with self.server.gateway_request():
                trigger.set()
                self.assertTrue(busy.wait(2))
                self.builder.assert_not_called()
            self.assertTrue(reloaded.wait(3))
            self.builder.assert_called_once()
        finally:
            stopping.set()
            trigger.set()
            watcher.join(2)
        self.assertFalse(watcher.is_alive())
