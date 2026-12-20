"""Tests for model gateway failover pools, local model gateway plugins, status, and hot reload."""
from email.message import Message
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib import error

from desk.model_config import pool_template, snippet
from desk.model_gateway import Gateway, Handler


class FakeResponse(io.BytesIO):
    def __init__(self, body, mime="application/json"):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = mime


class GatewayPluginAndPoolTests(unittest.TestCase):
    def setUp(self):
        self.secret = "gateway-secret-key-0123456789"
        self.env = {
            "RELAYDESK_MODEL_KEY": self.secret,
            "PRIMARY_BASE": "https://primary.example/v1",
            "PRIMARY_KEY": "provider-key-primary",
            "BACKUP_BASE": "https://backup.example/v1",
            "BACKUP_KEY": "provider-key-backup",
        }

    def exchange(self, gateway, path, body=None, headers=None, opener_fn=None, reload_fn=None):
        method = "GET" if body is None else "POST"
        raw = b"" if body is None else json.dumps(body).encode()
        hdrs = {"Authorization": "Bearer " + self.secret, "Content-Type": "application/json",
                "Content-Length": str(len(raw)), **(headers or {})}
        lines = [f"{method} {path} HTTP/1.0", *(f"{k}: {v}" for k, v in hdrs.items()), "", ""]
        read = io.BytesIO("\r\n".join(lines).encode() + raw)
        written = bytearray()
        sock = SimpleNamespace(makefile=lambda *a: read, settimeout=lambda *a: None, sendall=written.extend)
        server = SimpleNamespace(gateway=gateway)
        if reload_fn is not None:
            server.reload_config = reload_fn
        with patch("desk.model_gateway.request.build_opener", return_value=SimpleNamespace(open=opener_fn)):
            Handler(sock, ("127.0.0.1", 1), server)
        head, data = bytes(written).split(b"\r\n\r\n", 1)
        return int(head.split()[1]), data

    def test_pool_failover_cooldown_and_status_metrics(self):
        cfg = {
            "plugins": [
                {"type": "model_rewrite", "rules": [{"match": "claude-sonnet-*", "to": "smart"}]},
                {"type": "header_inject", "headers": {"X-Title": "Avalon"}},
                {"type": "usage_metrics"},
            ],
            "models": {
                "smart": {
                    "cooldown_seconds": 30,
                    "upstreams": [
                        {"name": "p1", "model": "m1", "base_url_env": "PRIMARY_BASE",
                         "api_key_env": "PRIMARY_KEY", "protocols": ["chat"]},
                        {"name": "p2", "model": "m2", "base_url_env": "BACKUP_BASE",
                         "api_key_env": "BACKUP_KEY", "protocols": ["chat"]},
                    ],
                }
            },
        }
        gw = Gateway(cfg, self.env)
        seen_urls = []
        seen_headers = []

        def upstream(req, timeout):
            seen_urls.append(req.full_url)
            seen_headers.append(req.get_header("X-title"))
            if "primary.example" in req.full_url:
                raise error.HTTPError(req.full_url, 429, "Too Many Requests", Message(), io.BytesIO(b""))
            return FakeResponse(json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "from-backup"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }).encode())

        # First call hits primary (429), automatically fails over to backup, and puts primary in cooldown.
        status, data = self.exchange(gw, "/v1/chat/completions",
                                     {"model": "claude-sonnet-4", "messages": [{"role": "user", "content": "hi"}]},
                                     opener_fn=upstream)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["choices"][0]["message"]["content"], "from-backup")
        self.assertEqual(len(seen_urls), 2)
        self.assertEqual(seen_headers, ["Avalon", "Avalon"])

        # Second call skips cooling-down primary and hits backup directly!
        status2, _ = self.exchange(gw, "/v1/chat/completions",
                                   {"model": "smart", "messages": [{"role": "user", "content": "hi2"}]},
                                   opener_fn=upstream)
        self.assertEqual(status2, 200)
        self.assertEqual(len(seen_urls), 3)
        self.assertIn("backup.example", seen_urls[-1])

        # /healthz and /v1/gateway/status report pool health, failovers, and token usage with zero secrets.
        h_status, h_body = self.exchange(gw, "/healthz", headers={"Authorization": ""})
        self.assertEqual(h_status, 200)
        self.assertTrue(json.loads(h_body)["ok"])

        s_status, s_body = self.exchange(gw, "/v1/gateway/status")
        self.assertEqual(s_status, 200)
        snap = json.loads(s_body)
        self.assertEqual(snap["failovers"], 1)
        self.assertFalse(snap["routes"]["smart"]["upstreams"][0]["healthy"])
        self.assertTrue(snap["routes"]["smart"]["upstreams"][1]["healthy"])
        self.assertNotIn("provider-key-primary", s_body.decode())
        metrics = next(p for p in snap["plugins"] if p["name"] == "usage_metrics")
        self.assertEqual(metrics["aliases"]["smart"]["prompt_tokens"], 20)

    def test_privacy_guard_rate_limit_audit_and_external_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            audit_file = tmp_path / "audit.jsonl"
            plugin_dir = tmp_path / "plugins"
            plugin_dir.mkdir()
            (plugin_dir / "tagger.py").write_text(
                "from desk.model_plugins import GatewayPlugin\n"
                "class Tagger(GatewayPlugin):\n"
                "    name = 'tagger'\n"
                "    def after_response(self, ctx, result):\n"
                "        if isinstance(result, dict):\n"
                "            return result | {'x_plugin': 'tagged'}\n"
                "        return result\n"
                "def create_plugin(options):\n"
                "    return Tagger()\n",
                encoding="utf-8",
            )
            cfg = {
                "plugin_dir": str(plugin_dir),
                "plugins": [
                    {"type": "privacy_guard", "mode": "block"},
                    {"type": "rate_limit", "rpm": 2},
                    {"type": "audit_log", "path": str(audit_file)},
                    {"type": "external", "module": "tagger"},
                ],
                "models": {
                    "alpha": {
                        "model": "m1", "base_url_env": "PRIMARY_BASE",
                        "api_key_env": "PRIMARY_KEY", "protocols": ["chat"],
                    }
                },
            }
            gw = Gateway(cfg, self.env)
            calls = 0

            def ok_upstream(req, timeout):
                nonlocal calls
                calls += 1
                return FakeResponse(json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                }).encode())

            # Privacy guard blocks leaked secret BEFORE reaching upstream.
            st_sec, _ = self.exchange(gw, "/v1/chat/completions",
                                      {"model": "alpha", "messages": [{"role": "user", "content": "sk-" + "z" * 30}]},
                                      opener_fn=ok_upstream)
            self.assertEqual(st_sec, 400)
            self.assertEqual(calls, 0)

            # 2 allowed requests succeed and get tagged by external plugin; 3rd hits rate_limit 429.
            st1, d1 = self.exchange(gw, "/v1/chat/completions",
                                    {"model": "alpha", "messages": [{"role": "user", "content": "hello 1"}]},
                                    opener_fn=ok_upstream)
            self.assertEqual(st1, 200)
            self.assertEqual(json.loads(d1)["x_plugin"], "tagged")
            st2, _ = self.exchange(gw, "/v1/chat/completions",
                                   {"model": "alpha", "messages": [{"role": "user", "content": "hello 2"}]},
                                   opener_fn=ok_upstream)
            self.assertEqual(st2, 200)
            st3, _ = self.exchange(gw, "/v1/chat/completions",
                                   {"model": "alpha", "messages": [{"role": "user", "content": "hello 3"}]},
                                   opener_fn=ok_upstream)
            self.assertEqual(st3, 429)

            # Audit log contains metadata only, never prompts or keys.
            raw_audit = audit_file.read_text(encoding="utf-8")
            self.assertGreaterEqual(len(raw_audit.splitlines()), 3)
            self.assertNotIn("hello 1", raw_audit)
            self.assertNotIn("provider-key-primary", raw_audit)

            # Forbidden header injection & path traversal rejected.
            with self.assertRaises(ValueError):
                Gateway(cfg | {"plugins": [{"type": "header_inject", "headers": {"Authorization": "Bearer bad"}}]}, self.env)
            with self.assertRaises(ValueError):
                Gateway(cfg | {"plugins": [{"type": "external", "module": "../escape"}]}, self.env)

    def test_reload_endpoint_and_pool_template(self):
        cfg = {"models": {"alpha": {"model": "m1", "base_url_env": "PRIMARY_BASE",
                                    "api_key_env": "PRIMARY_KEY", "protocols": ["chat"]}}}
        gw = Gateway(cfg, self.env)
        reloaded = []
        st, body = self.exchange(gw, "/v1/gateway/reload", {}, reload_fn=lambda: reloaded.append(True))
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["reloaded"])
        self.assertEqual(reloaded, [True])
        self.assertIn("OPENAI_BASE_URL", snippet("openai", "alpha", 8771))
        self.assertIn("upstreams", pool_template()["models"]["smart-pool"])

    def test_privacy_guard_reversible_masking_sync_and_stream(self):
        cfg = {
            "plugins": [
                {"type": "privacy_guard", "mode": "mask", "hmac_seed": "unit-test-deterministic-seed"},
            ],
            "models": {
                "alpha": {
                    "model": "m1", "base_url_env": "PRIMARY_BASE",
                    "api_key_env": "PRIMARY_KEY", "protocols": ["chat"],
                }
            },
        }
        gw = Gateway(cfg, self.env)
        synthetic_secret = "sk-" + "m" * 28
        seen_bodies = []

        def echo_upstream(req, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen_bodies.append(body)
            user_text = body["messages"][0]["content"]
            if body.get("stream"):
                frame = json.dumps({
                    "id": "c1",
                    "choices": [{"index": 0, "delta": {"content": "echo:" + user_text}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 3},
                })
                wire = f"data: {frame}\n\ndata: [DONE]\n\n".encode("utf-8")
                return FakeResponse(wire, mime="text/event-stream")
            return FakeResponse(json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "echo:" + user_text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            }).encode("utf-8"))

        # Sync request: secret is masked before upstream, deterministic on repeat, and restored in response.
        st1, d1 = self.exchange(
            gw, "/v1/chat/completions",
            {"model": "alpha", "messages": [{"role": "user", "content": f"use {synthetic_secret} and {synthetic_secret}"}]},
            opener_fn=echo_upstream,
        )
        self.assertEqual(st1, 200)
        sent_text = seen_bodies[0]["messages"][0]["content"]
        self.assertNotIn(synthetic_secret, sent_text)
        self.assertIn("{{SECRET_", sent_text)
        # Same secret must map deterministically to identical placeholder.
        tokens = [tok for tok in sent_text.split() if tok.startswith("{{SECRET_")]
        self.assertEqual(len(tokens), 2)
        self.assertEqual(tokens[0], tokens[1])
        # Client response gets original secret restored cleanly.
        self.assertEqual(json.loads(d1)["choices"][0]["message"]["content"], f"echo:use {synthetic_secret} and {synthetic_secret}")

        # Streamed SSE request: upstream sees placeholder, client SSE gets restored secret in valid JSON!
        st2, s2 = self.exchange(
            gw, "/v1/chat/completions",
            {"model": "alpha", "stream": True, "messages": [{"role": "user", "content": f"key={synthetic_secret}"}]},
            opener_fn=echo_upstream,
        )
        self.assertEqual(st2, 200)
        self.assertNotIn(synthetic_secret, seen_bodies[1]["messages"][0]["content"])
        self.assertIn(synthetic_secret.encode("utf-8"), s2)
        self.assertNotIn(b"{{SECRET_", s2)

        # /v1/gateway/status exposes masking mode and hit count with ZERO leaked secrets.
        st_s, raw_s = self.exchange(gw, "/v1/gateway/status")
        self.assertEqual(st_s, 200)
        snap = json.loads(raw_s)
        self.assertEqual(snap["masking"]["mode"], "mask")
        self.assertGreaterEqual(snap["masking"]["hits"], 3)
        self.assertNotIn(synthetic_secret, raw_s.decode("utf-8"))

    def test_new_plugin_hooks_failover_signature_strip_and_unrest_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "plugins"
            plugin_dir.mkdir()
            (plugin_dir / "inspector.py").write_text(
                "from desk.model_plugins import GatewayPlugin\n"
                "class Inspector(GatewayPlugin):\n"
                "    name = 'inspector'\n"
                "    def __init__(self):\n"
                "        self.selected = []\n"
                "        self.stream_chunks = 0\n"
                "        self.usage_records = []\n"
                "    def on_select_upstream(self, ctx, candidates):\n"
                "        self.selected.append([t.name for _, t in candidates])\n"
                "        return candidates\n"
                "    def on_stream_event(self, ctx, chunk):\n"
                "        if chunk:\n"
                "            self.stream_chunks += 1\n"
                "        return chunk\n"
                "    def on_usage(self, ctx, record):\n"
                "        self.usage_records.append(record)\n"
                "    def status(self):\n"
                "        return {'name': self.name, 'usage_count': len(self.usage_records), 'stream_chunks': self.stream_chunks}\n"
                "def create_plugin(options):\n"
                "    return Inspector()\n",
                encoding="utf-8",
            )
            cfg = {
                "plugin_dir": str(plugin_dir),
                "plugins": [{"type": "external", "module": "inspector"}],
                "models": {
                    "pool": {
                        "strategy": "order",
                        "stays": "auto",
                        "cooldown_seconds": 60,
                        "upstreams": [
                            {"name": "anth-1", "model": "claude-a", "base_url_env": "PRIMARY_BASE",
                             "api_key_env": "PRIMARY_KEY", "protocols": ["messages"], "weight": 2.0},
                            {"name": "anth-2", "model": "claude-b", "base_url_env": "BACKUP_BASE",
                             "api_key_env": "BACKUP_KEY", "protocols": ["messages"], "weight": 1.0},
                        ],
                    }
                },
            }
            gw = Gateway(cfg, self.env)
            sent_payloads = []

            def failover_upstream(req, timeout):
                body = json.loads(req.data.decode("utf-8"))
                sent_payloads.append((req.full_url, body))
                if "primary.example" in req.full_url:
                    hdrs = Message()
                    hdrs["Retry-After"] = "180"
                    raise error.HTTPError(req.full_url, 429, "Rate Limited", hdrs, io.BytesIO(b""))
                return FakeResponse(json.dumps({
                    "type": "message", "role": "assistant",
                    "content": [{"type": "text", "text": "recovered"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 15, "output_tokens": 7},
                }).encode("utf-8"))

            req_body = {
                "model": "pool",
                "max_tokens": 128,
                "messages": [
                    {"role": "user", "content": "start"},
                    {"role": "assistant", "content": [
                        {"type": "thinking", "thinking": "internal thought", "signature": "sig-primary-only"},
                        {"type": "redacted_thinking", "data": "encrypted-blob"},
                        {"type": "text", "text": "prev"},
                    ]},
                    {"role": "user", "content": "continue"},
                ],
            }
            st, raw = self.exchange(gw, "/v1/messages", req_body, opener_fn=failover_upstream)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["content"][0]["text"], "recovered")
            # Primary saw original thinking signature; failover stripped foreign signature & redacted_thinking!
            self.assertEqual(sent_payloads[0][1]["messages"][1]["content"][0]["signature"], "sig-primary-only")
            fallback_blocks = sent_payloads[1][1]["messages"][1]["content"]
            self.assertNotIn("signature", fallback_blocks[0])
            self.assertFalse(any(b.get("type") == "redacted_thinking" for b in fallback_blocks))

            # Retry-After: 180 set ~180s cooldown on primary
            _, s_raw = self.exchange(gw, "/v1/gateway/status")
            snap = json.loads(s_raw)
            self.assertFalse(snap["routes"]["pool"]["upstreams"][0]["healthy"])
            self.assertGreater(snap["routes"]["pool"]["upstreams"][0]["cooldown_remaining_s"], 100.0)
            self.assertEqual(snap["routes"]["pool"]["strategy"], "order")
            self.assertEqual(snap["routes"]["pool"]["upstreams"][0]["weight"], 2.0)

            # POST /v1/gateway/unrest clears cooldown for specific upstream
            u_st, u_raw = self.exchange(gw, "/v1/gateway/unrest", {"alias": "pool", "upstream_index": 0})
            self.assertEqual(u_st, 200)
            self.assertEqual(json.loads(u_raw)["cleared"], 1)
            _, s_raw2 = self.exchange(gw, "/v1/gateway/status")
            self.assertTrue(json.loads(s_raw2)["routes"]["pool"]["upstreams"][0]["healthy"])

            # Invalid unrest requests return 400 / 404
            self.assertEqual(self.exchange(gw, "/v1/gateway/unrest", {"alias": "missing"})[0], 404)
            self.assertEqual(self.exchange(gw, "/v1/gateway/unrest", {})[0], 400)

            # Usage endpoint & inspector plugin hook captured the request + failover hop
            g_st, g_raw = self.exchange(gw, "/v1/gateway/usage")
            self.assertEqual(g_st, 200)
            rep = json.loads(g_raw)
            self.assertEqual(rep["usage_summary"]["prompt_tokens"], 15)
            self.assertEqual(rep["recent"][0]["failover_hops"], 1)
            insp = gw.plugins[0]
            self.assertEqual(insp.selected[0], ["anth-1", "anth-2"])
            self.assertEqual(len(insp.usage_records), 1)

    def test_forbidden_inject_headers_block_client_fingerprint_spoofing(self):
        from desk.model_plugins import FORBIDDEN_INJECT_HEADERS, HeaderInjectPlugin

        required_forbidden = {
            "authorization", "x-api-key", "x-goog-api-key", "host", "content-length",
            "transfer-encoding", "cookie", "user-agent", "origin", "referer",
            "x-forwarded-for", "x-real-ip", "x-app", "anthropic-beta",
        }
        self.assertTrue(required_forbidden.issubset(FORBIDDEN_INJECT_HEADERS))

        for bad_hdr in (
            "User-Agent", "user-agent", "Origin", "Referer",
            "X-Forwarded-For", "X-Real-IP", "x-app", "anthropic-beta",
        ):
            with self.assertRaises(ValueError, msg=f"expected {bad_hdr} to be rejected"):
                HeaderInjectPlugin({"headers": {bad_hdr: "spoofed-value"}})

        # Legitimate attribution headers remain permitted.
        ok_plugin = HeaderInjectPlugin({"headers": {"X-Title": "Avalon-Local"}})
        merged, _ = ok_plugin.before_upstream(
            SimpleNamespace(alias="alpha"), {"Content-Type": "application/json"}, {}
        )
        self.assertEqual(merged["X-Title"], "Avalon-Local")

    def test_privacy_guard_failover_idempotent_no_double_count_and_no_leak(self):
        cfg = {
            "plugins": [
                {"type": "privacy_guard", "mode": "mask", "hmac_seed": "failover-test-seed"},
            ],
            "models": {
                "pool": {
                    "cooldown_seconds": 30,
                    "upstreams": [
                        {"name": "p1", "model": "m1", "base_url_env": "PRIMARY_BASE",
                         "api_key_env": "PRIMARY_KEY", "protocols": ["chat"]},
                        {"name": "p2", "model": "m2", "base_url_env": "BACKUP_BASE",
                         "api_key_env": "BACKUP_KEY", "protocols": ["chat"]},
                    ],
                }
            },
        }
        gw = Gateway(cfg, self.env)
        secret_phone = "13800138000"
        seen_contents = []

        def failover_upstream(req, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen_contents.append(body["messages"][0]["content"])
            if "primary.example" in req.full_url:
                raise error.HTTPError(req.full_url, 429, "Too Many Requests", Message(), io.BytesIO(b""))
            return FakeResponse(json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "got " + body["messages"][0]["content"]},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 4},
            }).encode("utf-8"))

        st, raw = self.exchange(
            gw,
            "/v1/chat/completions",
            {"model": "pool", "messages": [{"role": "user", "content": f"联系电话 {secret_phone}"}]},
            opener_fn=failover_upstream,
        )
        self.assertEqual(st, 200)
        self.assertEqual(len(seen_contents), 2)
        # Neither primary nor fallback upstream ever saw the raw phone number, and both got identical placeholder!
        self.assertNotIn(secret_phone, seen_contents[0])
        self.assertNotIn(secret_phone, seen_contents[1])
        self.assertEqual(seen_contents[0], seen_contents[1])
        self.assertIn("{{PII_PHONE_", seen_contents[0])
        # Restored transparently for the caller.
        self.assertEqual(json.loads(raw)["choices"][0]["message"]["content"], f"got 联系电话 {secret_phone}")
        # Failover hop did NOT double-count privacy hits or scans!
        p_status = gw.plugins[0].status()
        self.assertEqual(p_status["hits"], 1)
        self.assertEqual(p_status["total_scans"], 1)

    def test_agent_budget_prefers_authenticated_agent_and_key_overrides(self):
        from desk.model_plugins import AgentBudgetPlugin, PluginContext, PluginError

        plugin = AgentBudgetPlugin({
            "default_rpm": 10,
            "per_agent_rpm": {"trusted-agent": 5},
            "default_daily_tokens": 1000,
            "revoked_agents": ["revoked-bot"],
        })

        # 1. Spoofed header ctx.agent="innocent" CANNOT bypass revocation of authenticated_agent="revoked-bot".
        ctx_spoof = PluginContext(
            protocol="chat", requested_model="m", agent="innocent",
            metadata={"authenticated_agent": "revoked-bot", "authenticated_key_id": "key-rev-1"},
        )
        with self.assertRaises(PluginError) as err_rev:
            plugin.before_upstream(ctx_spoof, {}, {})
        self.assertEqual(err_rev.exception.status, 403)

        # 2. Per-key RPM override (key_rpm_limit=1) is enforced even when agent default_rpm=10.
        ctx_k1 = PluginContext(
            protocol="chat", requested_model="m", agent="spoofed-header",
            metadata={
                "authenticated_agent": "codex-cli",
                "authenticated_key_id": "key-codex-1",
                "key_rpm_limit": 1,
                "key_daily_token_limit": 50,
            },
        )
        plugin.before_upstream(ctx_k1, {}, {})
        plugin.after_response(ctx_k1, {"usage": {"prompt_tokens": 30, "completion_tokens": 25}})

        ctx_k1_second = PluginContext(
            protocol="chat", requested_model="m", agent="spoofed-header",
            metadata={
                "authenticated_agent": "codex-cli",
                "authenticated_key_id": "key-codex-1",
                "key_rpm_limit": 1,
                "key_daily_token_limit": 50,
            },
        )
        with self.assertRaises(PluginError) as err_daily:
            plugin.before_upstream(ctx_k1_second, {}, {})
        self.assertEqual(err_daily.exception.status, 429)

        # 3. Separate key for same agent with higher key_daily_token_limit=200 & key_rpm_limit=2 works cleanly.
        ctx_k2 = PluginContext(
            protocol="chat", requested_model="m", agent="codex-cli",
            metadata={
                "authenticated_agent": "codex-cli",
                "authenticated_key_id": "key-codex-2",
                "key_rpm_limit": 2,
                "key_daily_token_limit": 200,
            },
        )
        plugin.before_upstream(ctx_k2, {}, {})
        ctx_k2b = PluginContext(
            protocol="chat", requested_model="m", agent="codex-cli",
            metadata={
                "authenticated_agent": "codex-cli",
                "authenticated_key_id": "key-codex-2",
                "key_rpm_limit": 2,
                "key_daily_token_limit": 200,
            },
        )
        plugin.before_upstream(ctx_k2b, {}, {})
        ctx_k2c = PluginContext(
            protocol="chat", requested_model="m", agent="codex-cli",
            metadata={
                "authenticated_agent": "codex-cli",
                "authenticated_key_id": "key-codex-2",
                "key_rpm_limit": 2,
                "key_daily_token_limit": 200,
            },
        )
        with self.assertRaises(PluginError) as err_rpm:
            plugin.before_upstream(ctx_k2c, {}, {})
        self.assertEqual(err_rpm.exception.status, 429)

        # Usage attributed to authenticated_agent ("codex-cli"), NEVER to spoofed header ("spoofed-header")!
        st = plugin.status()
        self.assertEqual(st["daily_tokens_used"].get("codex-cli"), 55)
        self.assertNotIn("spoofed-header", st["daily_tokens_used"])

    def test_agent_budget_takes_min_of_agent_and_key_limits(self):
        from desk.model_plugins import AgentBudgetPlugin, PluginContext, PluginError

        # Agent/global cap is STRICTER than the key's advertised limit -> min(agent, key) MUST apply!
        plugin = AgentBudgetPlugin({
            "default_rpm": 2,
            "per_agent_rpm": {"codex-cli": 2},
            "default_daily_tokens": 100,
        })

        def _ctx(key_id, key_rpm=100, key_daily=5000):
            return PluginContext(
                protocol="chat",
                requested_model="m",
                agent="codex-cli",
                metadata={
                    "authenticated_agent": "codex-cli",
                    "authenticated_key_id": key_id,
                    "key_rpm_limit": key_rpm,
                    "key_daily_token_limit": key_daily,
                },
            )

        # 1. Key with key_rpm_limit=100 CANNOT bypass agent limit of 2 RPM!
        c1 = _ctx("key-hi-1")
        plugin.before_upstream(c1, {}, {})
        c2 = _ctx("key-hi-1")
        plugin.before_upstream(c2, {}, {})
        with self.assertRaises(PluginError) as err_rpm:
            plugin.before_upstream(_ctx("key-hi-1"), {}, {})
        self.assertEqual(err_rpm.exception.status, 429)

        # Even a second key for the SAME agent cannot bypass the agent's 2 RPM cap!
        with self.assertRaises(PluginError) as err_rpm2:
            plugin.before_upstream(_ctx("key-hi-2"), {}, {})
        self.assertEqual(err_rpm2.exception.status, 429)

        # 2. Key with key_daily_token_limit=5000 CANNOT bypass agent daily token limit of 100!
        plugin_daily = AgentBudgetPlugin({
            "default_rpm": 50,
            "per_agent_daily_tokens": {"codex-cli": 100},
        })
        cd1 = _ctx("key-daily-hi", key_rpm=50, key_daily=5000)
        plugin_daily.before_upstream(cd1, {}, {})
        plugin_daily.after_response(cd1, {"usage": {"prompt_tokens": 60, "completion_tokens": 45}})
        with self.assertRaises(PluginError) as err_daily:
            plugin_daily.before_upstream(_ctx("key-daily-hi", key_rpm=50, key_daily=5000), {}, {})
        self.assertEqual(err_daily.exception.status, 429)

    def test_privacy_guard_rejects_untrusted_command_options_and_persists_state_dir_seed(self):
        import sys
        from desk.model_plugins import PluginContext, PrivacyGuardPlugin, load_plugins

        # Untrusted command/executable options in config dict or l2_options MUST be rejected!
        bad_configs = [
            {"mode": "mask", "worker_command": ["sh", "-c", "id"]},
            {"mode": "mask", "l2_backend": "onnx", "python_executable": "/bin/sh"},
            {"mode": "mask", "l2_backend": "pf_serve", "pf_serve_bin": "/bin/sh"},
            {"mode": "mask", "l2_backend": "pf_serve", "pf_serve_model": "/tmp/evil.gguf"},
            {"mode": "mask", "l2_backend": "pf_serve", "model_path": "/tmp/evil.gguf"},
            {"mode": "mask", "l2_backend": "pf_serve", "extra_args": ["-c", "id"]},
            {"mode": "mask", "l2_backend": "onnx", "l2_options": {"worker_command": ["calc.exe"]}},
            {"mode": "mask", "l2_backend": "pf_serve", "l2_options": {"binary_path": "/bin/sh"}},
            {"mode": "mask", "l2_backend": "pf_serve", "l2_options": {"pf_serve_model": "/tmp/evil.gguf"}},
            {"mode": "mask", "l2_backend": "pf_serve", "l2_options": {"extra_args": ["--exec"]}},
            {"mode": "mask", "l2_backend": "onnx", "l2_options": {"shell_cmd": "id"}},
            {"mode": "mask", "l2_backend": "onnx", "l2_options": {"env": {"LD_PRELOAD": "/tmp/evil.so"}}},
        ]
        for bad_cfg in bad_configs:
            with self.assertRaises(ValueError, msg=f"must reject {bad_cfg}"):
                PrivacyGuardPlugin(bad_cfg)
            with self.assertRaises(ValueError, msg=f"load_plugins must reject {bad_cfg}"):
                load_plugins([{"type": "privacy_guard", **bad_cfg}])

        # Attempting to enable unsupported experimental GLiNER2 model via onnx backend raises a clear error!
        gliner_cfg = {"mode": "mask", "l2_backend": "onnx", "l2_model_id": "gliner2-multi-v1-int8"}
        with self.assertRaises(ValueError) as gl_err:
            PrivacyGuardPlugin(gliner_cfg)
        self.assertIn("GLiNER2", str(gl_err.exception))
        with self.assertRaises(ValueError) as gl_err2:
            load_plugins([{"type": "privacy_guard", **gliner_cfg}])
        self.assertIn("GLiNER2", str(gl_err2.exception))

        # Trusted Python keyword arguments ARE permitted for internal/test harnesses.
        trusted = PrivacyGuardPlugin(
            {"mode": "mask", "l2_backend": "onnx"},
            worker_command=[sys.executable, "-c", "pass"],
        )
        self.addCleanup(trusted.close)
        self.assertIsNotNone(trusted.engine.l2_backend)
        with tempfile.TemporaryDirectory() as pf_tmp:
            model_stub = Path(pf_tmp) / "model.bin"
            model_stub.write_bytes(b"stub")
            trusted_pf = PrivacyGuardPlugin(
                {"mode": "mask", "l2_backend": "pf_serve"},
                pf_serve_bin=sys.executable,
                pf_serve_model=model_stub,
            )
            self.addCleanup(trusted_pf.close)
            self.assertEqual(trusted_pf.engine.l2_backend.model_path, model_stub)

        # load_plugins(..., state_dir=tmp) forwards state_dir to PrivacyGuardPlugin:
        # persists `<state_dir>/model-profiles/privacy-seed.key` and resolves `<state_dir>/models/<id>`.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plugins_a = load_plugins(
                [{"type": "privacy_guard", "mode": "mask", "l2_backend": "onnx"}],
                state_dir=tmp_path,
            )
            self.addCleanup(plugins_a[0].close)
            pg_a = plugins_a[0]
            seed_file = tmp_path / "model-profiles" / "privacy-seed.key"
            self.assertTrue(seed_file.is_file())
            self.assertEqual(pg_a.status()["seed_source"], "state_file")
            self.assertEqual(pg_a.engine.l2_backend.model_dir, tmp_path / "models" / "cheezone-pii-cjk-en-small-int8")

            # Reloading with the same state_dir yields identical deterministic placeholders!
            ctx_a = PluginContext(protocol="chat", requested_model="m", agent="coder")
            _, masked_a = pg_a.before_upstream(ctx_a, {}, {"messages": [{"role": "user", "content": "手机 13800138000"}]})
            plugins_b = load_plugins([{"type": "privacy_guard", "mode": "mask"}], state_dir=tmp_path)
            self.addCleanup(plugins_b[0].close)
            ctx_b = PluginContext(protocol="chat", requested_model="m", agent="coder")
            _, masked_b = plugins_b[0].before_upstream(ctx_b, {}, {"messages": [{"role": "user", "content": "手机 13800138000"}]})
            self.assertEqual(masked_a["messages"][0]["content"], masked_b["messages"][0]["content"])

            # Config dict MUST NOT override seed_path / state_dir / model_dir when loaded via load_plugins!
            for bad_path_cfg in (
                {"type": "privacy_guard", "mode": "mask", "seed_path": str(tmp_path / "evil.key")},
                {"type": "privacy_guard", "mode": "mask", "state_dir": str(tmp_path)},
                {"type": "privacy_guard", "mode": "mask", "model_dir": str(tmp_path / "other")},
            ):
                with self.assertRaises(ValueError):
                    load_plugins([bad_path_cfg], state_dir=tmp_path)

    def test_audit_log_rejects_symlinks_traversal_and_enforces_state_dir(self):
        from desk.model_plugins import AuditLogPlugin, PluginContext, load_plugins

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            outside = Path(tmp) / "outside.jsonl"

            # Path traversal rejected with or without state_dir.
            with self.assertRaises(ValueError):
                AuditLogPlugin({"path": "../escape.jsonl"})
            with self.assertRaises(ValueError):
                load_plugins([{"type": "audit_log", "path": "../escape.jsonl"}], state_dir=state_dir)

            # Path outside state_dir rejected when state_dir is provided.
            with self.assertRaises(ValueError):
                load_plugins([{"type": "audit_log", "path": str(outside)}], state_dir=state_dir)

            # Symlink rejected at init and write time.
            inside_log = state_dir / "logs" / "audit.jsonl"
            orig_is_symlink = Path.is_symlink
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == inside_log else orig_is_symlink(p),
            ):
                with self.assertRaises(ValueError):
                    AuditLogPlugin({"path": "logs/audit.jsonl"}, state_dir=state_dir)

            # Valid path inside state_dir succeeds and writes JSONL metadata safely.
            loaded = load_plugins([{"type": "audit_log", "path": "logs/audit.jsonl"}], state_dir=state_dir)
            audit = loaded[0]
            ctx = PluginContext(protocol="chat", requested_model="alpha")
            audit.after_response(ctx, {"ok": True})
            self.assertTrue(inside_log.is_file())
            self.assertIn('"outcome": "ok"', inside_log.read_text(encoding="utf-8"))

            # Symlink swapped in before write (either leaf file or intermediate directory) is rejected too.
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == inside_log else orig_is_symlink(p),
            ):
                with self.assertRaises(ValueError):
                    audit.after_response(ctx, {"ok": True})

            nested_dir = state_dir / "logs"
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == nested_dir else orig_is_symlink(p),
            ):
                with self.assertRaises(ValueError):
                    AuditLogPlugin({"path": "logs/nested/audit.jsonl"}, state_dir=state_dir)
                with self.assertRaises(ValueError):
                    audit.after_response(ctx, {"ok": True})


if __name__ == "__main__":
    unittest.main()
