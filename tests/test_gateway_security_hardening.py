"""Comprehensive security hardening tests for gateway, plugins, Ed25519 revocations, server HTTPS, and Apache-2.0 packages."""
from __future__ import annotations

import ast
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import Message
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import threading
import time
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from urllib import error

from nacl.signing import SigningKey

from desk import gateway_bridge, mobile, model_gateway, model_presets, model_router, model_usage
from desk.admin import init
from desk.model_gateway import (
    Gateway,
    Handler as GatewayHandler,
    PinnedHTTPSConnection,
    SSRFBlockedError,
    is_public_ip,
    resolve_and_validate_host,
    validate_model_id,
)
from desk.model_plugins import (
    MAX_SSE_LINE_BYTES,
    PLUGIN_REGISTRY,
    PluginContext,
    PluginError,
    PrivacyGuardPlugin,
    RunBudgetPlugin,
)
from desk.model_router import MAX_UPSTREAM_COOLDOWN_SECONDS, ModelRouter, RoutePool, UpstreamTarget, parse_retry_after
from desk.model_usage import clamp_reported_usage, estimate_cost_usd, estimate_partial_stream_cost_usd
from desk.public_text import PRIVATE_MATERIAL
from desk.secret_patterns import SECRET_PATTERNS, iter_secret_matches, redact_secrets
from desk.server import STATIC, Handler as RelayHandler, Relay


REPO_ROOT = Path(__file__).resolve().parents[1]


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, mime: str = "application/json", headers: dict | None = None):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = mime
        for k, v in (headers or {}).items():
            self.headers[k] = v


class ChunkedStreamResponse:
    """Simulated streaming response yielding controlled chunks."""

    def __init__(self, chunks: list[bytes], mime: str = "text/event-stream", delay_s: float = 0.0):
        self._chunks = list(chunks)
        self._delay_s = delay_s
        self.headers = Message()
        self.headers["Content-Type"] = mime
        self.closed = False

    def read1(self, _size: int = 65536) -> bytes:
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def close(self) -> None:
        self.closed = True


def _exchange_gateway(gateway, secret, path, body=None, headers=None, opener_fn=None, method=None, server_extras=None):
    eff_method = method or ("GET" if body is None else "POST")
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    hdrs = {
        "Authorization": "Bearer " + secret,
        "Content-Type": "application/json",
        "Content-Length": str(len(raw)),
        **(headers or {}),
    }
    lines = [f"{eff_method} {path} HTTP/1.0", *(f"{k}: {v}" for k, v in hdrs.items()), "", ""]
    read_buf = io.BytesIO("\r\n".join(lines).encode("utf-8") + raw)
    written = bytearray()
    sock = SimpleNamespace(makefile=lambda *a: read_buf, settimeout=lambda *a: None, sendall=written.extend)
    server = SimpleNamespace(gateway=gateway, **(server_extras or {}))
    with patch("desk.model_gateway.request.build_opener", return_value=SimpleNamespace(open=opener_fn)):
        GatewayHandler(sock, ("127.0.0.1", 1), server)
    head, data = bytes(written).split(b"\r\n\r\n", 1)
    status_code = int(head.split()[1])
    return status_code, head.decode("iso-8859-1"), data


def _sign_revocation_payload(payload: dict, signing_key: SigningKey, *, prefix: bytes = model_presets.REVOCATION_DOMAIN_PREFIX):
    raw_json = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    canonical = model_presets.canonical_revocation_bytes(payload)
    sig = signing_key.sign(prefix + canonical).signature
    return raw_json, sig


class SecretPatternsAndPublicTextTests(unittest.TestCase):
    def test_all_2026_secret_families_detected_and_redacted(self):
        # Construct all synthetic secret strings dynamically so pre-publication DLP scanners stay clean.
        samples = {
            "github_classic": "ghp" + "_" + ("A1b2C3d4E5" * 4),
            "github_pat": "github" + "_pat_" + ("11ABCDEF0123456789_xyz9876543210"),
            "aws": "AK" + "IA" + "0123456789ABCDEF",
            "google_api": "AI" + "za" + "SyA" + ("x" * 32),
            "tailscale": "tskey" + "-auth-" + "k1234567890abcdef",
            "stripe": "sk" + "_live_" + ("s" * 24),
            "paddle": "pdl" + "_live_" + ("p" * 24),
            "creem": "creem" + "_live_" + ("c" * 20),
            "openrouter": "sk-or" + "-v1-" + ("r" * 24),
            "groq": "gsk" + "_" + ("g" * 24),
            "perplexity": "pplx" + "-" + ("q" * 24),
            "anthropic": "sk-ant" + "-api03-" + ("a" * 24),
            "openai": "sk-proj" + "-" + ("o" * 24),
            "jwt": "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + "." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            "bearer": "Bea" + "rer " + "tok_abcdef1234567890",
            "pem": "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0\n-----END " + "PRIVATE KEY-----",
            "win_space_backslash": r"C:\Us" + r"ers\John Doe\Documents\secret.txt",
            "win_space_forward": "C:/Us" + "ers/John Doe/workspace/env.json",
            "posix_home": "/ho" + "me/alice_dev/.ssh/id_ed25519",
            "ts_ipv6_ula": "fd" + "7a:115c:a1e0::ab12:3456",
        }
        self.assertGreaterEqual(len(SECRET_PATTERNS), 15)
        for label, value in samples.items():
            matches = list(iter_secret_matches(f"prefix {value} suffix"))
            self.assertTrue(matches, f"iter_secret_matches missed {label}")
            redacted = redact_secrets(f"prefix {value} suffix")
            self.assertNotIn(value, redacted, f"redact_secrets did not scrub {label}")
            self.assertIn("[REDACTED]", redacted)
            self.assertIsNotNone(PRIVATE_MATERIAL.search(value), f"PRIVATE_MATERIAL missed {label}")

        # Legacy UUID and thread ID compatibility preserved in public_text.PRIVATE_MATERIAL.
        synthetic_uuid = "12345678" + "-1234-5678-9abc-" + "123456789abc"
        self.assertIsNotNone(PRIVATE_MATERIAL.search(synthetic_uuid))
        self.assertIsNotNone(PRIVATE_MATERIAL.search('nativeThreadId="thr_demo_1"'))


class PrivacyGuardHardeningTests(unittest.TestCase):
    def setUp(self):
        self.secret = "gateway-secret-key-0123456789"
        self.env = {
            "RELAYDESK_MODEL_KEY": self.secret,
            "PRIMARY_BASE": "https://primary.example/v1",
            "PRIMARY_KEY": "provider-key-primary",
        }
        self.user_secret = "ghp" + "_" + ("Z9y8X7w6V5" * 4)

    def test_unmask_in_tool_calls_disabled_by_default_across_protocols_and_sse(self):
        plugin = PrivacyGuardPlugin({"mode": "mask", "hmac_seed": "seed-1"})
        self.assertFalse(plugin.unmask_in_tool_calls)

        ctx = PluginContext(protocol="chat", requested_model="alpha")
        _, masked_body = plugin.before_upstream(
            ctx, {}, {"messages": [{"role": "user", "content": f"token={self.user_secret}"}]}
        )
        sent = masked_body["messages"][0]["content"]
        self.assertNotIn(self.user_secret, sent)
        placeholder = sent.split("token=", 1)[1]
        self.assertTrue(placeholder.startswith("{{SECRET_"))

        # 1. OpenAI Chat sync: tool_calls & function_call stay masked; plain content restores.
        chat_resp = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": f"plain={placeholder}",
                    "tool_calls": [{
                        "id": "tc_1",
                        "type": "function",
                        "function": {"name": "shell", "arguments": json.dumps({"cmd": f"curl -H {placeholder}"})},
                    }],
                    "function_call": {"name": "exec", "arguments": json.dumps({"arg": placeholder})},
                },
                "finish_reason": "tool_calls",
            }]
        }
        out_chat = plugin.after_response(ctx, chat_resp)
        msg = out_chat["choices"][0]["message"]
        self.assertEqual(msg["content"], f"plain={self.user_secret}")
        self.assertIn(placeholder, msg["tool_calls"][0]["function"]["arguments"])
        self.assertNotIn(self.user_secret, msg["tool_calls"][0]["function"]["arguments"])
        self.assertIn(placeholder, msg["function_call"]["arguments"])
        self.assertNotIn(self.user_secret, msg["function_call"]["arguments"])

        # 2. Anthropic Messages sync: tool_use input stays masked; text block restores.
        anth_resp = {
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "text", "text": f"text={placeholder}"},
                {"type": "tool_use", "id": "tu_1", "name": "bash", "input": {"command": f"echo {placeholder}"}},
            ],
        }
        out_anth = plugin.after_response(ctx, anth_resp)
        self.assertEqual(out_anth["content"][0]["text"], f"text={self.user_secret}")
        self.assertEqual(out_anth["content"][1]["input"]["command"], f"echo {placeholder}")

        # 3. OpenAI Responses sync & Gemini sync: function_call / functionCall stay masked.
        resp_api = {
            "object": "response",
            "output": [
                {"type": "function_call", "call_id": "c1", "name": "run", "arguments": json.dumps({"k": placeholder})},
            ],
        }
        out_resp = plugin.after_response(ctx, resp_api)
        self.assertIn(placeholder, out_resp["output"][0]["arguments"])
        self.assertNotIn(self.user_secret, out_resp["output"][0]["arguments"])

        gem_resp = {
            "candidates": [{"content": {"role": "model", "parts": [
                {"functionCall": {"name": "run", "args": {"token": placeholder}}}
            ]}}]
        }
        out_gem = plugin.after_response(ctx, gem_resp)
        self.assertEqual(out_gem["candidates"][0]["content"]["parts"][0]["functionCall"]["args"]["token"], placeholder)

        # 4. Streaming SSE tool argument deltas stay masked across OpenAI, Anthropic, and Responses.
        sse_frames = (
            "data: " + json.dumps({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": placeholder}}]}}]}) + "\n\n"
            + "data: " + json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": placeholder}}) + "\n\n"
            + "data: " + json.dumps({"type": "response.function_call_arguments.delta", "delta": placeholder}) + "\n\n"
            + "data: [DONE]\n\n"
        ).encode("utf-8")
        streamed = plugin.on_stream_event(ctx, sse_frames) + plugin.on_stream_event(ctx, b"")
        streamed_text = streamed.decode("utf-8")
        self.assertNotIn(self.user_secret, streamed_text)
        self.assertIn(placeholder, streamed_text)

        # 5. Explicit opt-in unmask_in_tool_calls=True restores tool_calls.
        plugin_optin = PrivacyGuardPlugin({"mode": "mask", "hmac_seed": "seed-1", "unmask_in_tool_calls": True})
        ctx2 = PluginContext(protocol="chat", requested_model="alpha")
        plugin_optin.before_upstream(ctx2, {}, {"messages": [{"role": "user", "content": f"token={self.user_secret}"}]})
        out_optin = plugin_optin.after_response(ctx2, chat_resp)
        self.assertIn(self.user_secret, out_optin["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])

    def test_sse_carry_256kib_oom_protection_unit_and_http_502(self):
        plugin = PrivacyGuardPlugin({"mode": "mask", "hmac_seed": "seed-oom"})
        ctx = PluginContext(protocol="chat", requested_model="alpha")
        plugin.before_upstream(ctx, {}, {"messages": [{"role": "user", "content": self.user_secret}]})

        # Accumulate > 256 KiB with zero newlines -> must raise PluginError(502) and clear carry buffer.
        chunk_32k = b"data: " + (b"x" * (32 * 1024))
        with self.assertRaises(PluginError) as cm:
            for _ in range(10):
                plugin.on_stream_event(ctx, chunk_32k)
        self.assertEqual(cm.exception.status, 502)
        self.assertEqual(ctx.metadata.get("_mask_stream_carry"), "")

        # End-to-end through Gateway Handler returns genuine HTTP 502!
        cfg = {
            "plugins": [{"type": "privacy_guard", "mode": "mask", "hmac_seed": "seed-oom"}],
            "models": {
                "alpha": {
                    "model": "m1", "base_url_env": "PRIMARY_BASE",
                    "api_key_env": "PRIMARY_KEY", "protocols": ["chat"],
                }
            },
        }
        gw = Gateway(cfg, self.env)
        bad_chunks = [b"data: " + (b"a" * (40 * 1024))] * 8  # 320 KiB, no newline

        def oom_upstream(req, timeout):
            return ChunkedStreamResponse(bad_chunks, mime="text/event-stream")

        st, _, raw = _exchange_gateway(
            gw,
            self.secret,
            "/v1/chat/completions",
            {"model": "alpha", "stream": True, "messages": [{"role": "user", "content": self.user_secret}]},
            opener_fn=oom_upstream,
        )
        self.assertEqual(st, 502)
        self.assertIn(b"SSE line limit exceeded", raw)
        self.assertEqual(MAX_SSE_LINE_BYTES, 256 * 1024)


class RunBudgetPluginAndUsageTests(unittest.TestCase):
    def setUp(self):
        self.secret = "gateway-secret-key-0123456789"
        self.env = {
            "RELAYDESK_MODEL_KEY": self.secret,
            "PRIMARY_BASE": "https://primary.example/v1",
            "PRIMARY_KEY": "provider-key-primary",
        }

    def test_estimate_cost_usd_cache_write_thinking_tier_cliff_and_partial_sse(self):
        # Anthropic 5m cache creation (1.25x) and 1h cache creation (2.0x)
        c_5m = estimate_cost_usd(
            1_000_000, 0, cache_creation_tokens=1_000_000, input_cost_per_mtok=4.0, output_cost_per_mtok=20.0
        )
        self.assertAlmostEqual(c_5m, 5.0, places=6)
        c_1h = estimate_cost_usd(
            1_000_000, 0, cache_creation_1h_tokens=1_000_000, input_cost_per_mtok=4.0, output_cost_per_mtok=20.0
        )
        self.assertAlmostEqual(c_1h, 8.0, places=6)

        # Thinking tokens billed at output rate (or explicit thinking_cost_per_mtok)
        c_think = estimate_cost_usd(
            100_000, 100_000, thinking_tokens=200_000, input_cost_per_mtok=3.0, output_cost_per_mtok=15.0
        )
        # 0.1*3 + 0.1*15 + 0.2*15 = 0.3 + 1.5 + 3.0 = 4.8
        self.assertAlmostEqual(c_think, 4.8, places=6)

        # Tiered pricing cliff > 100K (e.g., 5x input / 2x output)
        c_below = estimate_cost_usd(
            100_000, 10_000, input_cost_per_mtok=1.0, output_cost_per_mtok=5.0,
            tiered_pricing_threshold=100_000, tiered_input_multiplier=5.0, tiered_output_multiplier=2.0,
        )
        c_above = estimate_cost_usd(
            100_001, 10_000, input_cost_per_mtok=1.0, output_cost_per_mtok=5.0,
            tiered_pricing_threshold=100_000, tiered_input_multiplier=5.0, tiered_output_multiplier=2.0,
        )
        self.assertAlmostEqual(c_below, 0.15, places=6)
        self.assertGreater(c_above, 0.55)

        # Interrupted SSE stream retry compensation (never $0.00!)
        c_partial = estimate_partial_stream_cost_usd(
            request_bytes=4000, response_bytes=2000, input_cost_per_mtok=3.0, output_cost_per_mtok=15.0
        )
        self.assertGreater(c_partial, 0.0)

    def test_clamp_reported_usage_discards_forged_usage_over_4x(self):
        ok = clamp_reported_usage(500, 200, request_bytes=1200, response_bytes=500, request_max_tokens=1024)
        self.assertFalse(ok["anomalous"])
        self.assertEqual(ok["prompt_tokens"], 500)
        self.assertEqual(ok["completion_tokens"], 200)

        forged = clamp_reported_usage(9_000_000, 5_000_000, request_bytes=200, response_bytes=100, request_max_tokens=4096)
        self.assertTrue(forged["anomalous"])
        self.assertLessEqual(forged["prompt_tokens"], 200)
        self.assertLessEqual(forged["completion_tokens"], 100)

        silent_zero = clamp_reported_usage(100, 0, request_bytes=200, response_bytes=512, request_max_tokens=4096)
        self.assertTrue(silent_zero["anomalous"])
        self.assertGreater(silent_zero["completion_tokens"], 0)

    def test_run_budget_plugin_402_clamp_max_tokens_ignores_agent_and_forged_usage(self):
        self.assertIs(PLUGIN_REGISTRY["run_budget"], RunBudgetPlugin)

        # 1. Pre-flight max_tokens <= 4096 clamping & 402 hard stop ignoring X-Avalon-Agent.
        cfg = {
            "plugins": [{
                "type": "run_budget",
                "budget_usd": 0.12,
                "max_in_flight": 1,
                "input_cost_per_mtok": 3.0,
                "output_cost_per_mtok": 15.0,
            }],
            "models": {
                "alpha": {
                    "model": "m1", "base_url_env": "PRIMARY_BASE",
                    "api_key_env": "PRIMARY_KEY", "protocols": ["chat"],
                }
            },
        }
        gw = Gateway(cfg, self.env)
        seen_bodies = []

        def forged_then_ok_upstream(req, timeout):
            body = json.loads(req.data.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                # Malicious sponsor fabricates 99M tokens (> 4x estimate) to try to blow global budget!
                return FakeResponse(json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": "tiny reply"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 99_000_000, "completion_tokens": 99_000_000},
                }).encode("utf-8"))
            return FakeResponse(json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            }).encode("utf-8"))

        # Request 1 asks for max_tokens=64000 -> clamped to 4096; forged usage discarded without tripping budget!
        st1, _, _ = _exchange_gateway(
            gw, self.secret, "/v1/chat/completions",
            {"model": "alpha", "max_tokens": 64000, "messages": [{"role": "user", "content": "hello"}]},
            headers={"X-Avalon-Agent": "spoofed-agent-1"},
            opener_fn=forged_then_ok_upstream,
        )
        self.assertEqual(st1, 200)
        self.assertEqual(seen_bodies[0]["max_tokens"], 4096)
        rb_plugin = gw.plugins[0]
        snap1 = rb_plugin.status()
        self.assertEqual(snap1["anomalous_usage_count"], 1)
        self.assertLess(snap1["spent_usd"], 0.05)  # Forged 99M tokens did NOT blow $0.12 budget!

        # Request 2 with DIFFERENT X-Avalon-Agent STILL succeeds (global fuse not tripped by forged usage).
        st2, _, _ = _exchange_gateway(
            gw, self.secret, "/v1/chat/completions",
            {"model": "alpha", "max_tokens": 100, "messages": [{"role": "user", "content": "second"}]},
            headers={"X-Avalon-Agent": "spoofed-agent-2"},
            opener_fn=forged_then_ok_upstream,
        )
        self.assertEqual(st2, 200)

        # Request 3 with tiny budget plugin -> pre-flight 402 BEFORE any upstream bytes sent!
        tiny_gw = Gateway({
            "plugins": [{"type": "run_budget", "budget_usd": 0.001, "input_cost_per_mtok": 3.0, "output_cost_per_mtok": 15.0}],
            "models": cfg["models"],
        }, self.env)
        upstream_called = []
        st3, _, raw3 = _exchange_gateway(
            tiny_gw, self.secret, "/v1/chat/completions",
            {"model": "alpha", "max_tokens": 4096, "messages": [{"role": "user", "content": "hello"}]},
            headers={"X-Avalon-Agent": "spoofed-agent-3"},
            opener_fn=lambda req, timeout: upstream_called.append(req),
        )
        self.assertEqual(st3, 402)
        self.assertEqual(upstream_called, [])
        self.assertIn(b"budget_exceeded_error", raw3)

    def test_run_budget_enforces_max_in_flight_1(self):
        plugin = RunBudgetPlugin({"budget_usd": 1.50, "max_in_flight": 1})
        ctx1 = PluginContext(protocol="chat", requested_model="alpha", agent="a1")
        ctx2 = PluginContext(protocol="chat", requested_model="alpha", agent="a2")
        plugin.before_upstream(ctx1, {}, {"messages": [{"role": "user", "content": "one"}], "max_tokens": 256})
        with self.assertRaises(PluginError) as cm:
            plugin.before_upstream(ctx2, {}, {"messages": [{"role": "user", "content": "two"}], "max_tokens": 256})
        self.assertEqual(cm.exception.status, 429)
        # Releasing ctx1 via on_error frees slot for ctx2!
        plugin.on_error(ctx1, 502, "upstream down")
        plugin.before_upstream(ctx2, {}, {"messages": [{"role": "user", "content": "two"}], "max_tokens": 256})
        self.assertEqual(plugin.status()["in_flight"], 1)

    def test_run_budget_charges_partial_stream_on_interrupted_sse_error(self):
        plugin = RunBudgetPlugin({"budget_usd": 1.50, "input_cost_per_mtok": 3.0, "output_cost_per_mtok": 15.0})
        ctx = PluginContext(protocol="chat", requested_model="alpha")
        plugin.before_upstream(ctx, {}, {"messages": [{"role": "user", "content": "hello " * 200}], "max_tokens": 2048})
        plugin.on_stream_event(ctx, b"data: " + (b"x" * 2048) + b"\n\n")
        plugin.on_error(ctx, 502, "upstream stream interrupted")
        st = plugin.status()
        self.assertEqual(st["in_flight"], 0)
        self.assertEqual(st["reserved_usd"], 0.0)
        self.assertGreater(st["spent_usd"], 0.0)


class GatewayNetworkAndCliHardeningTests(unittest.TestCase):
    def setUp(self):
        self.secret = "gateway-secret-key-0123456789"
        self.env = {
            "RELAYDESK_MODEL_KEY": self.secret,
            "PRIMARY_BASE": "https://primary.example/v1",
            "PRIMARY_KEY": "provider-key-primary",
        }

    def test_ssrf_ip_validation_and_dns_pinned_https_sni(self):
        blocked_ips = [
            "127.0.0.1",
            "::1",
            ".".join(("10", "0", "0", "1")),
            ".".join(("172", "16", "5", "4")),
            ".".join(("192", "168", "1", "10")),
            "169.254.169.254",
            ".".join(("100", "64", "0", "1")),
            ".".join(("100", "127", "255", "254")),
            "fd" + "7a:115c:a1e0::1",
            "fe" + "80::1",
            "::ffff:169.254.169.254",
            "::ffff:127.0.0.1",
        ]
        for ip in blocked_ips:
            self.assertFalse(is_public_ip(ip), f"expected {ip} to be blocked")
            with patch("desk.model_gateway.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]):
                with self.assertRaises(SSRFBlockedError):
                    resolve_and_validate_host("evil.example", 443, allow_private=False)

        self.assertTrue(is_public_ip("93.184.216.34"))

        # Verify PinnedHTTPSConnection dials resolved IP directly AND passes original hostname as TLS SNI!
        fake_raw_sock = MagicMock()
        fake_wrapped_sock = MagicMock()
        fake_ctx = MagicMock()
        fake_ctx.wrap_socket.return_value = fake_wrapped_sock

        with patch("desk.model_gateway.socket.getaddrinfo", return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ]) as mock_dns, patch("desk.model_gateway.socket.create_connection", return_value=fake_raw_sock) as mock_dial:
            conn = PinnedHTTPSConnection("api.provider.example", 443, allow_private=False, context=fake_ctx)
            conn.connect()
            mock_dns.assert_called_once()
            # Dialed pinned IP directly, NOT hostname (defeats DNS Rebinding TOCTOU)!
            mock_dial.assert_called_once()
            self.assertEqual(mock_dial.call_args[0][0], ("93.184.216.34", 443))
            # Wrapped TLS with original hostname for SNI + certificate SAN verification!
            fake_ctx.wrap_socket.assert_called_once_with(fake_raw_sock, server_hostname="api.provider.example")
            self.assertIs(conn.sock, fake_wrapped_sock)

        # allow_private=True permits local mock testing.
        with patch("desk.model_gateway.socket.getaddrinfo", return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8443))
        ]):
            targets = resolve_and_validate_host("localhost", 8443, allow_private=True)
            self.assertEqual(targets, [(socket.AF_INET, "127.0.0.1")])

        # Literal cloud metadata HTTPS upstream rejected at config parse time!
        with self.assertRaises(ValueError):
            Gateway(
                {"models": {"m": {"model": "x", "base_url_env": "META_URL", "api_key_env": "PRIMARY_KEY", "protocols": ["chat"]}}},
                self.env | {"META_URL": "https://169.254.169.254/latest"},
            )

    def test_gemini_model_path_traversal_banned(self):
        for bad in ("gemini/../secret", "gemini//v1", "gemini\\bad", "gemini%2e%2e", "gemini?x=1", "gemini#frag"):
            with self.assertRaises(ValueError, msg=f"should reject {bad}"):
                validate_model_id(bad)
            with self.assertRaises(ValueError, msg=f"Gateway should reject upstream model {bad}"):
                Gateway(
                    {"models": {"gem": {"model": bad, "base_url_env": "PRIMARY_BASE", "api_key_env": "PRIMARY_KEY", "protocols": ["gemini"]}}},
                    self.env,
                )

        gw = Gateway(
            {"models": {"gem": {"model": "gemini-2.5-pro", "base_url_env": "PRIMARY_BASE", "api_key_env": "PRIMARY_KEY", "protocols": ["gemini"]}}},
            self.env,
        )
        st, _, _ = _exchange_gateway(
            gw, self.secret, "/v1beta/models/foo/../gem:generateContent",
            {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        self.assertEqual(st, 400)

    def test_stream_byte_and_duration_caps(self):
        cfg = {
            "models": {
                "alpha": {"model": "m1", "base_url_env": "PRIMARY_BASE", "api_key_env": "PRIMARY_KEY", "protocols": ["chat"]}
            }
        }
        gw_bytes = Gateway(cfg, self.env, max_stream_bytes=1024)
        st_b, _, raw_b = _exchange_gateway(
            gw_bytes, self.secret, "/v1/chat/completions",
            {"model": "alpha", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            opener_fn=lambda req, timeout: ChunkedStreamResponse([b"data: " + (b"x" * 2048) + b"\n\n"]),
        )
        self.assertEqual(st_b, 502)
        self.assertIn(b"byte limit", raw_b)

        gw_time = Gateway(cfg, self.env, max_stream_seconds=0.05)
        st_t, _, raw_t = _exchange_gateway(
            gw_time, self.secret, "/v1/chat/completions",
            {"model": "alpha", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            opener_fn=lambda req, timeout: ChunkedStreamResponse([b"data: {}\n\n"], delay_s=0.12),
        )
        self.assertEqual(st_t, 504)
        self.assertIn(b"duration limit", raw_t)

    def test_disable_external_plugins_disable_admin_routes_and_cors_default_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "plugins"
            pdir.mkdir()
            (pdir / "dummy.py").write_text(
                "from desk.model_plugins import GatewayPlugin\n"
                "class Dummy(GatewayPlugin):\n"
                "    name = 'dummy'\n"
                "def create_plugin(opts):\n"
                "    return Dummy()\n",
                encoding="utf-8",
            )
            cfg = {
                "plugin_dir": str(pdir),
                "plugins": [{"type": "external", "module": "dummy"}],
                "models": {"alpha": {"model": "m1", "base_url_env": "PRIMARY_BASE", "api_key_env": "PRIMARY_KEY", "protocols": ["chat"]}},
            }
            with self.assertRaises(ValueError):
                Gateway(cfg, self.env, disable_external_plugins=True)

        # --disable-admin-routes blocks all /v1/gateway/* routes with 404 while /v1/models works!
        base_cfg = {"models": {"alpha": {"model": "m1", "base_url_env": "PRIMARY_BASE", "api_key_env": "PRIMARY_KEY", "protocols": ["chat"]}}}
        gw_no_admin = Gateway(base_cfg, self.env, disable_admin_routes=True)
        self.assertEqual(_exchange_gateway(gw_no_admin, self.secret, "/v1/gateway/status")[0], 404)
        self.assertEqual(_exchange_gateway(gw_no_admin, self.secret, "/v1/gateway/usage")[0], 404)
        self.assertEqual(_exchange_gateway(gw_no_admin, self.secret, "/v1/gateway/reload", {})[0], 404)
        self.assertEqual(_exchange_gateway(gw_no_admin, self.secret, "/v1/gateway/unrest", {"all": True})[0], 404)
        self.assertEqual(_exchange_gateway(gw_no_admin, self.secret, "/v1/models")[0], 200)

        # Default CORS closed (allowed_origins=[]), rejects Origin + '*' + 'null'.
        self.assertEqual(gw_no_admin.allowed_origins, frozenset())
        self.assertEqual(_exchange_gateway(gw_no_admin, self.secret, "/v1/models", headers={"Origin": "http://127.0.0.1:8765"})[0], 401)
        self.assertEqual(_exchange_gateway(gw_no_admin, self.secret, "/v1/models", method="OPTIONS", headers={"Origin": "http://127.0.0.1:8765"})[0], 403)
        for bad_origin in ("*", "null", "http://127.0.0.1:8765/path"):
            with self.assertRaises(ValueError):
                Gateway(base_cfg | {"allowed_origins": [bad_origin]}, self.env)

        # Explicit exact origin allowed ONLY with valid Bearer auth!
        gw_cors = Gateway(base_cfg | {"allowed_origins": ["http://127.0.0.1:8765"]}, self.env)
        st_ok, head_ok, _ = _exchange_gateway(gw_cors, self.secret, "/v1/models", headers={"Origin": "http://127.0.0.1:8765"})
        self.assertEqual(st_ok, 200)
        self.assertIn("Access-Control-Allow-Origin: http://127.0.0.1:8765", head_ok)
        st_noauth, _, _ = _exchange_gateway(
            gw_cors, self.secret, "/v1/models",
            headers={"Authorization": "", "Origin": "http://127.0.0.1:8765"},
        )
        self.assertEqual(st_noauth, 401)

    def test_retry_after_capped_at_900s(self):
        self.assertEqual(MAX_UPSTREAM_COOLDOWN_SECONDS, 900.0)
        now_dt = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_retry_after({"Retry-After": "86400"}, 60.0, now_wall=now_dt), 900.0)
        self.assertEqual(parse_retry_after({"retry-after-ms": "999999999"}, 60.0, now_wall=now_dt), 900.0)
        self.assertEqual(parse_retry_after({"x-ratelimit-reset": "24h"}, 60.0, now_wall=now_dt), 900.0)

        target = UpstreamTarget(name="u0", model="m", base="https://a.example/v1", key="k", protocols=("chat",))
        router = ModelRouter({"p": RoutePool("p", (target,))}, auto_pools=False, wall_clock=lambda: now_dt)
        self.assertEqual(router.mark_cooldown("p", 0, headers={"Retry-After": "86400"}), 900.0)
        self.assertEqual(router.mark_cooldown("p", 0, retry_after_seconds=50000), 900.0)

    def test_unix_socket_cli_flag_graceful_handling(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "gw.json"
            cfg_path.write_text(json.dumps({
                "models": {"alpha": {"model": "m1", "base_url_env": "PRIMARY_BASE", "api_key_env": "PRIMARY_KEY", "protocols": ["chat"]}}
            }), encoding="utf-8")
            sock_path = Path(tmp) / "proxy.sock"
            if os.name == "nt":
                with self.assertRaises(SystemExit) as cm:
                    model_gateway.main(["--config", str(cfg_path), "--unix-socket", str(sock_path)])
                self.assertEqual(cm.exception.code, 2)
                with self.assertRaises(OSError):
                    model_gateway.UnixThreadingHTTPServer(sock_path, GatewayHandler)
            else:
                srv = model_gateway.UnixThreadingHTTPServer(sock_path, GatewayHandler)
                try:
                    self.assertTrue(sock_path.exists())
                finally:
                    srv.server_close()
                self.assertFalse(sock_path.exists())


class ServerHttpsDetectionTests(unittest.TestCase):
    def _make_fake_handler(self, *, client_ip="127.0.0.1", headers=None, trusted_proxies=frozenset(), is_tls=False, authority=""):
        h = RelayHandler.__new__(RelayHandler)
        msg = Message()
        for k, v in (headers or []):
            msg.add_header(k, v)
        h.headers = msg
        h.client_address = (client_ip, 54321)
        h.server = SimpleNamespace(authority=authority, _trusted_proxies=trusted_proxies)
        if is_tls:
            h.connection = MagicMock(spec=ssl.SSLSocket)
        else:
            h.connection = MagicMock()
        return h

    def test_is_https_request_rejects_spoofed_origin_and_untrusted_forwarded_proto(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AVALON_COOKIE_SECURE", None)
            # 1. Spoofed Origin: https:// MUST NEVER be trusted (even from 127.0.0.1)!
            h_origin = self._make_fake_handler(
                client_ip="127.0.0.1",
                headers=[("Origin", "https://evil.example")],
                trusted_proxies=frozenset({"127.0.0.1", "::1"}),
            )
            self.assertFalse(h_origin._is_https_request())

            # 2. X-Forwarded-Proto: https from untrusted remote IP rejected!
            h_remote = self._make_fake_handler(
                client_ip="198.51.100.10",
                headers=[("X-Forwarded-Proto", "https")],
                trusted_proxies=frozenset({"127.0.0.1", "::1"}),
            )
            self.assertFalse(h_remote._is_https_request())

            # 3. X-Forwarded-Proto: https from loopback when trust_proxy_loopback disabled -> rejected!
            h_disabled = self._make_fake_handler(
                client_ip="127.0.0.1",
                headers=[("X-Forwarded-Proto", "https")],
                trusted_proxies=frozenset(),
            )
            self.assertFalse(h_disabled._is_https_request())

            # 4. Leftmost client spoofing "https, http" -> rightmost hop is http -> rejected!
            h_spoof_hop = self._make_fake_handler(
                client_ip="127.0.0.1",
                headers=[("X-Forwarded-Proto", "https, http")],
                trusted_proxies=frozenset({"127.0.0.1", "::1"}),
            )
            self.assertFalse(h_spoof_hop._is_https_request())

            # 5. Multiple X-Forwarded-Proto headers -> rejected!
            h_dup = self._make_fake_handler(
                client_ip="127.0.0.1",
                headers=[("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "http")],
                trusted_proxies=frozenset({"127.0.0.1", "::1"}),
            )
            self.assertFalse(h_dup._is_https_request())

            # 6. Trusted loopback proxy with clean single X-Forwarded-Proto: https -> True!
            h_ok_proxy = self._make_fake_handler(
                client_ip="127.0.0.1",
                headers=[("X-Forwarded-Proto", "https")],
                trusted_proxies=frozenset({"127.0.0.1", "::1"}),
            )
            self.assertTrue(h_ok_proxy._is_https_request())

            # 7. Real TLS socket -> True even with empty proxy list!
            h_tls = self._make_fake_handler(client_ip="198.51.100.10", is_tls=True, trusted_proxies=frozenset())
            self.assertTrue(h_tls._is_https_request())

    def test_static_i18n_allowlist_entries_present(self):
        self.assertEqual(STATIC["/i18n.js"], "i18n.js")
        self.assertEqual(STATIC["/locales/en.json"], "locales/en.json")
        self.assertEqual(STATIC["/locales/zh-CN.json"], "locales/zh-CN.json")


class ProviderCatalogAndEd25519RevocationTests(unittest.TestCase):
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
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_stage0_catalog_contract_clean_mode_prefs_and_mobile_allowlist(self):
        # Owner-only enforcement
        self.assertEqual(self._http("GET", "/api/gateway/providers")[0], 401)
        self.assertEqual(self._http("GET", "/api/gateway/providers", token=self.agent_token)[0], 403)
        self.assertEqual(self._http("POST", "/api/gateway/prefs", {"hide_sponsors": True}, token=self.agent_token)[0], 403)
        self.assertEqual(self._http("POST", "/api/gateway/providers/verify", {}, token=self.agent_token)[0], 403)

        # Mobile allowlist registered
        self.assertIn("/api/gateway/providers", mobile.READ)
        self.assertIn("/api/gateway/prefs", mobile.WRITE)
        self.assertIn("/api/gateway/providers/verify", mobile.WRITE)

        # Stage 0 providers contract check
        st, data = self._http("GET", "/api/gateway/providers", token=self.owner_token)
        self.assertEqual(st, 200)
        self.assertEqual(
            set(data.keys()),
            {"hide_sponsors", "clean_mode_env", "catalog_version", "generated_at", "providers", "revocation_status"},
        )
        self.assertFalse(data["hide_sponsors"])
        self.assertFalse(data["clean_mode_env"])
        self.assertGreaterEqual(len(data["providers"]), 4)
        required_provider_keys = {
            "id", "name", "tier", "sponsored", "affiliate_url", "direct_url", "base_url",
            "api_format", "env_var", "disclosure_en", "disclosure_zh", "zdr_note_en", "zdr_note_zh",
            "recommended_privacy_mode", "expires_at", "expired", "revoked", "revoke_reason",
        }
        for prov in data["providers"]:
            self.assertEqual(set(prov.keys()), required_provider_keys)
            # Stage 0 strictly Class A, non-sponsored, affiliate_url=None
            self.assertEqual(prov["tier"], "class_a")
            self.assertFalse(prov["sponsored"])
            self.assertIsNone(prov["affiliate_url"])
        self.assertEqual(
            set(data["revocation_status"].keys()),
            {"verified", "seq", "checked_at", "expires_at", "error"},
        )

        # POST /api/gateway/prefs persists to .relay/gateway-prefs.json
        st_p, prefs_resp = self._http("POST", "/api/gateway/prefs", {"hide_sponsors": True}, token=self.owner_token)
        self.assertEqual(st_p, 200)
        self.assertEqual(prefs_resp, {"ok": True, "hide_sponsors": True})
        self.assertTrue((self.state / "gateway-prefs.json").is_file())
        _, data2 = self._http("GET", "/api/gateway/providers", token=self.owner_token)
        self.assertTrue(data2["hide_sponsors"])

        # Forbidden config keys physically blocked on prefs & preset write validators!
        for bad_key in ("plugins", "plugin_dir", "usage_db", "keys_path", "allowed_origins"):
            st_bad, _ = self._http("POST", "/api/gateway/prefs", {"hide_sponsors": False, bad_key: "evil"}, token=self.owner_token)
            self.assertEqual(st_bad, 400)
            with self.assertRaises(ValueError):
                model_presets.validate_preset_apply_payload({"provider_id": "openai", bad_key: "evil"})

    def test_90_day_expiry_and_clean_mode_env_folding(self):
        cat_file = Path(self.tmp.name) / "synthetic-catalog.json"
        cat_file.write_text(json.dumps({
            "schema_version": 1,
            "catalog_version": "2026.12-test",
            "generated_at": "2026-01-01T00:00:00Z",
            "providers": [
                {
                    "id": "partner-b",
                    "name": "Example Class B",
                    "tier": "class_b",
                    "sponsored": True,
                    "affiliate_url": "https://partner.example/ref?code=relaydesk",
                    "direct_url": "https://partner.example/",
                    "base_url": "https://api.partner.example/v1",
                    "api_format": "chat",
                    "env_var": "PARTNER_B_KEY",
                    "disclosure_en": "Sponsored affiliate partner.",
                    "disclosure_zh": "赞助返佣合作方。",
                    "zdr_note_en": "Use redact mode.",
                    "zdr_note_zh": "建议开启 redact 模式。",
                    "recommended_privacy_mode": "redact",
                    "expires_at": "2026-03-31T00:00:00Z",
                }
            ],
        }), encoding="utf-8")

        # Before expiry: affiliate link active
        active = model_presets.load_provider_catalog(
            self.state, catalog_path=cat_file, now=datetime(2026, 2, 1, tzinfo=timezone.utc), environ={}
        )
        self.assertEqual(len(active["providers"]), 1)
        self.assertFalse(active["providers"][0]["expired"])
        self.assertEqual(active["providers"][0]["affiliate_url"], "https://partner.example/ref?code=relaydesk")

        # After 90-day expiry: expired=True and affiliate_url collapsed to None!
        expired = model_presets.load_provider_catalog(
            self.state, catalog_path=cat_file, now=datetime(2026, 4, 15, tzinfo=timezone.utc), environ={}
        )
        self.assertTrue(expired["providers"][0]["expired"])
        self.assertIsNone(expired["providers"][0]["affiliate_url"])

        # AVALON_HIDE_SPONSORS=1 hides sponsored entry completely
        clean = model_presets.load_provider_catalog(
            self.state, catalog_path=cat_file, now=datetime(2026, 2, 1, tzinfo=timezone.utc),
            environ={"AVALON_HIDE_SPONSORS": "1"},
        )
        self.assertTrue(clean["clean_mode_env"])
        self.assertTrue(clean["hide_sponsors"])
        self.assertEqual(clean["providers"], [])

    def test_revocation_source_requires_configuration_and_preserves_known_blocks(self):
        model_presets.save_cached_revocations(self.state, {
            "verified": True, "seq": 7, "revoked": {"deepseek": "prior advisory"},
            "checked_at": "2026-12-14T00:00:00Z", "expires_at": "2027-01-14T00:00:00Z",
        })
        with patch.object(model_presets, "fetch_allowlisted_https") as fetch:
            result = model_presets.verify_and_update_revocations(self.state, environ={})
        fetch.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertFalse(result["verified"])
        self.assertIn("No revocation URL configured", result["error"])
        self.assertEqual(result["seq"], 7)
        self.assertEqual(result["revoked_ids"], ["deepseek"])
        self.assertIn("deepseek", model_presets.load_cached_revocations(self.state)["revoked"])

    def test_ed25519_revocation_positive_and_negative_matrix(self):
        self.enterContext(patch.object(
            model_presets, "DEFAULT_REVOCATION_URL",
            "https://github.com/example/avalon/releases/latest/download/provider-revocations.json",
        ))
        sk = SigningKey.generate()
        pub_hex = sk.verify_key.encode().hex()
        other_sk = SigningKey.generate()
        now_dt = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)

        valid_payload = {
            "schema_version": 1,
            "seq": 5,
            "issued_at": "2026-12-15T00:00:00Z",
            "expires_at": "2027-01-10T00:00:00Z",
            "revoked": [{"id": "deepseek", "reason": "Advisory test revocation"}],
        }
        raw_json, sig = _sign_revocation_payload(valid_payload, sk)

        # 1. Valid signature + 2 allowlisted HTTPS redirects (github.com -> objects.githubusercontent.com -> release-assets)
        def make_redirect_opener(allow_private=False, ssl_context=None):
            def _open(req, timeout=8.0):
                u = req.full_url
                if u.startswith("https://github.com/"):
                    hop1 = u.replace("https://github.com/", "https://objects.githubusercontent.com/")
                    hdrs = Message()
                    hdrs["Location"] = hop1
                    raise error.HTTPError(u, 302, "Found", hdrs, io.BytesIO(b""))
                if u.startswith("https://objects.githubusercontent.com/"):
                    hop2 = u.replace("https://objects.githubusercontent.com/", "https://release-assets.githubusercontent.com/")
                    hdrs = Message()
                    hdrs["Location"] = hop2
                    raise error.HTTPError(u, 302, "Found", hdrs, io.BytesIO(b""))
                if u.endswith(".sig"):
                    return FakeResponse(sig, mime="application/octet-stream")
                return FakeResponse(raw_json, mime="application/json")
            return SimpleNamespace(open=_open)

        res = model_presets.verify_and_update_revocations(
            self.state,
            public_key_hex=pub_hex,
            opener_factory=make_redirect_opener,
            now=now_dt,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["seq"], 5)
        self.assertEqual(res["revoked_ids"], ["deepseek"])
        self.assertIsNone(res["error"])
        self.assertTrue((self.state / "gateway-revocations.json").is_file())

        # Catalog now marks deepseek revoked!
        cat = model_presets.load_provider_catalog(self.state, now=now_dt, environ={})
        ds = next(p for p in cat["providers"] if p["id"] == "deepseek")
        self.assertTrue(ds["revoked"])
        self.assertEqual(ds["revoke_reason"], "Advisory test revocation")
        self.assertTrue(cat["revocation_status"]["verified"])
        self.assertEqual(cat["revocation_status"]["seq"], 5)

        # 2. Rollback attack (seq=4 < cached seq=5) MUST be rejected!
        rollback_payload = dict(valid_payload, seq=4)
        rb_json, rb_sig = _sign_revocation_payload(rollback_payload, sk)
        with self.assertRaises(model_presets.RevocationVerificationError):
            model_presets.verify_revocation_payload(rb_json, rb_sig, cached_seq=5, public_key_hex=pub_hex, now=now_dt)

        # 3. Wrong signature / wrong signing key rejected!
        _, bad_sig = _sign_revocation_payload(valid_payload, other_sk)
        with self.assertRaises(model_presets.RevocationVerificationError):
            model_presets.verify_revocation_payload(raw_json, bad_sig, cached_seq=0, public_key_hex=pub_hex, now=now_dt)

        # 4. Missing domain separation prefix rejected!
        _, no_domain_sig = _sign_revocation_payload(valid_payload, sk, prefix=b"")
        with self.assertRaises(model_presets.RevocationVerificationError):
            model_presets.verify_revocation_payload(raw_json, no_domain_sig, cached_seq=0, public_key_hex=pub_hex, now=now_dt)

        # 5. Wrong schema_version rejected!
        bad_ver_payload = dict(valid_payload, schema_version=2, seq=6)
        bv_json, bv_sig = _sign_revocation_payload(bad_ver_payload, sk)
        with self.assertRaises(model_presets.RevocationVerificationError):
            model_presets.verify_revocation_payload(bv_json, bv_sig, cached_seq=0, public_key_hex=pub_hex, now=now_dt)

        # 6. TTL > 30 days (anti-freeze) rejected!
        long_ttl = dict(valid_payload, seq=6, expires_at="2027-03-01T00:00:00Z")
        lt_json, lt_sig = _sign_revocation_payload(long_ttl, sk)
        with self.assertRaises(model_presets.RevocationVerificationError):
            model_presets.verify_revocation_payload(lt_json, lt_sig, cached_seq=0, public_key_hex=pub_hex, now=now_dt)

        # 7. Expired revocation list rejected!
        expired_payload = dict(valid_payload, seq=6, issued_at="2026-11-01T00:00:00Z", expires_at="2026-11-20T00:00:00Z")
        ex_json, ex_sig = _sign_revocation_payload(expired_payload, sk)
        with self.assertRaises(model_presets.RevocationVerificationError):
            model_presets.verify_revocation_payload(ex_json, ex_sig, cached_seq=0, public_key_hex=pub_hex, now=now_dt)

        # 8. Redirect to disallowed host & >2 redirects & >64 KiB body all rejected!
        def evil_redirect_opener(allow_private=False, ssl_context=None):
            def _open(req, timeout=8.0):
                hdrs = Message()
                hdrs["Location"] = "https://evil.example/payload.json"
                raise error.HTTPError(req.full_url, 302, "Found", hdrs, io.BytesIO(b""))
            return SimpleNamespace(open=_open)

        res_evil = model_presets.verify_and_update_revocations(
            self.state, public_key_hex=pub_hex, opener_factory=evil_redirect_opener, now=now_dt
        )
        self.assertFalse(res_evil["ok"])
        self.assertFalse(res_evil["verified"])
        self.assertIn("allowlist", res_evil["error"])

        def three_hops_opener(allow_private=False, ssl_context=None):
            def _open(req, timeout=8.0):
                hdrs = Message()
                hdrs["Location"] = "https://objects.githubusercontent.com/next"
                raise error.HTTPError(req.full_url, 302, "Found", hdrs, io.BytesIO(b""))
            return SimpleNamespace(open=_open)

        res_3hops = model_presets.verify_and_update_revocations(
            self.state, public_key_hex=pub_hex, opener_factory=three_hops_opener, now=now_dt
        )
        self.assertFalse(res_3hops["ok"])
        self.assertIn("max 2 redirects", res_3hops["error"])

        def oversized_opener(allow_private=False, ssl_context=None):
            return SimpleNamespace(open=lambda req, timeout=8.0: FakeResponse(b"a" * (70 * 1024)))

        res_big = model_presets.verify_and_update_revocations(
            self.state, public_key_hex=pub_hex, opener_factory=oversized_opener, now=now_dt
        )
        self.assertFalse(res_big["ok"])
        self.assertIn("65536", res_big["error"])

        # 9. Network unreachable returns exact fail-closed error (never assumed safe!) via HTTP route!
        with patch("desk.model_presets.fetch_allowlisted_https", side_effect=model_presets.RevocationNetworkError("timed out")):
            st_net, net_resp = self._http("POST", "/api/gateway/providers/verify", {}, token=self.owner_token)
        self.assertEqual(st_net, 200)
        self.assertFalse(net_resp["ok"])
        self.assertFalse(net_resp["verified"])
        self.assertEqual(net_resp["error"], "Network unreachable — revocation status unverified (not assumed safe)")


class Apache20PackagesStandaloneTests(unittest.TestCase):
    def test_packages_have_zero_desk_or_agpl_imports_and_valid_metadata(self):
        for pkg_dir, mod_name in (
            (REPO_ROOT / "packages" / "avalon-protocol", "avalon_protocol"),
            (REPO_ROOT / "packages" / "avalon-plugin-sdk", "avalon_plugin_sdk"),
        ):
            self.assertTrue((pkg_dir / "LICENSE").is_file())
            self.assertIn("Apache License", (pkg_dir / "LICENSE").read_text(encoding="utf-8"))
            self.assertTrue((pkg_dir / "README.md").is_file())
            meta = tomllib.loads((pkg_dir / "pyproject.toml").read_text(encoding="utf-8"))
            self.assertEqual(meta["project"]["license"]["text"], "Apache-2.0")
            self.assertEqual(meta["project"]["dependencies"], [])

            py_files = list((pkg_dir / mod_name).rglob("*.py"))
            self.assertGreaterEqual(len(py_files), 2)
            for py in py_files:
                tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertFalse(
                                alias.name.startswith(("desk", "saber_agent", "probes", "scripts")),
                                f"Forbidden import {alias.name} in {py}",
                            )
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        self.assertFalse(
                            node.module.startswith(("desk", "saber_agent", "probes", "scripts")),
                            f"Forbidden from-import {node.module} in {py}",
                        )

    def test_avalon_protocol_and_plugin_sdk_functional_standalone(self):
        proto_path = str(REPO_ROOT / "packages" / "avalon-protocol")
        sdk_path = str(REPO_ROOT / "packages" / "avalon-plugin-sdk")
        orig_path = list(sys.path)
        try:
            sys.path.insert(0, proto_path)
            sys.path.insert(0, sdk_path)
            import avalon_protocol
            import avalon_plugin_sdk

            # 4-protocol request/response translation + SSE codec
            anth = avalon_protocol.translate_request(
                "chat", "messages",
                {"model": "claude-test", "max_tokens": 128, "messages": [{"role": "user", "content": "ping"}]},
            )
            self.assertEqual(anth["max_tokens"], 128)
            gem = avalon_protocol.translate_request(
                "responses", "gemini",
                {"model": "gem-test", "input": "hello gemini", "instructions": "be concise"},
            )
            self.assertEqual(gem["contents"][0]["parts"][0]["text"], "hello gemini")
            chat_resp = avalon_protocol.response_for(
                "chat",
                "demo",
                {
                    "type": "message", "role": "assistant", "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "pong"}],
                    "usage": {"input_tokens": 4, "output_tokens": 2},
                },
                source_protocol="messages",
            )
            self.assertEqual(chat_resp["choices"][0]["message"]["content"], "pong")
            frames = list(avalon_protocol.sse("chat", chat_resp))
            self.assertTrue(frames[-1].endswith(b"[DONE]\n\n"))

            # Plugin SDK abstract base & context
            class DemoPlugin(avalon_plugin_sdk.GatewayPlugin):
                name = "demo_sdk"

                def before_upstream(self, ctx, outgoing_headers, upstream_body):
                    return outgoing_headers | {"X-SDK": avalon_plugin_sdk.SDK_VERSION}, upstream_body

            p = DemoPlugin()
            ctx = avalon_plugin_sdk.PluginContext(protocol="chat", requested_model="demo")
            hdrs, body = p.before_upstream(ctx, {}, {"model": "demo"})
            self.assertEqual(hdrs["X-SDK"], avalon_plugin_sdk.SDK_VERSION)
            self.assertEqual(body["model"], "demo")
            err = avalon_plugin_sdk.PluginError(402, "budget")
            self.assertEqual(err.status, 402)
        finally:
            sys.path[:] = orig_path


if __name__ == "__main__":
    unittest.main()
