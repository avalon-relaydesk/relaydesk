"""Comprehensive tests for desk/privacy_engine.py, desk/privacy_models.py,
desk/privacy_onnx_worker.py, and PrivacyGuardPlugin v2 four-protocol SSE restoration.
"""
from __future__ import annotations

from email.message import Message
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib import error as urlerror, request as urlrequest

from desk.model_plugins import PluginContext, PluginError, PrivacyGuardPlugin
from desk.privacy_engine import (
    PLACEHOLDER_RE,
    PiiDetectorBackend,
    PiiSpan,
    PrivacyBackendError,
    PrivacyBlockedError,
    PrivacyEngine,
    _run_with_timeout,
    find_partial_placeholder_tail,
    is_valid_bank_card,
    is_valid_cn_id,
    load_or_create_seed,
    luhn_check,
    shannon_entropy,
)
from desk.privacy_models import (
    OllamaPiiBackend,
    OnnxPiiBackend,
    PRIVACY_MODEL_CATALOG,
    PfServePiiBackend,
    PrivacyModelManager,
    _JsonLineWorkerClient,
    _SafeHttpsRedirectHandler,
    _build_ssl_context,
    _validate_download_base_url,
    create_pii_backend,
)
from desk.privacy_onnx_worker import (
    GLINER2_UNSUPPORTED_REASON,
    chunk_text_with_overlap,
    decode_bio_entities,
    trim_span_boundaries,
)


def _feed_sse(plugin: PrivacyGuardPlugin, ctx: PluginContext, raw_wire: bytes, *, step: int = 0) -> str:
    """Feed SSE wire bytes (either full frames or sliced every `step` bytes) through on_stream_event."""
    out = []
    if step and step > 0:
        for i in range(0, len(raw_wire), step):
            emitted = plugin.on_stream_event(ctx, raw_wire[i:i + step])
            if emitted:
                out.append(emitted)
    else:
        emitted = plugin.on_stream_event(ctx, raw_wire)
        if emitted:
            out.append(emitted)
    tail = plugin.on_stream_event(ctx, b"")
    if tail:
        out.append(tail)
    return b"".join(out).decode("utf-8")


def _parse_sse_data_frames(sse_text: str) -> list[dict]:
    frames = []
    for line in sse_text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                frames.append(json.loads(payload))
    return frames


class _MockL2Backend(PiiDetectorBackend):
    def __init__(self, *, spans_fn=None, fail_exc=None, delay_s: float = 0.0, model_id: str = "mock-l2"):
        self._spans_fn = spans_fn
        self._fail_exc = fail_exc
        self._delay_s = delay_s
        self._model_id = model_id
        self.calls: list[tuple[str, list[str] | None]] = []

    def detect(self, text: str, custom_labels: list[str] | None = None) -> list[PiiSpan]:
        self.calls.append((text, custom_labels))
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        if self._fail_exc is not None:
            raise self._fail_exc
        if self._spans_fn is not None:
            return self._spans_fn(text, custom_labels)
        return []

    def health(self) -> dict:
        return {"ok": self._fail_exc is None, "backend": "mock", "model_id": self._model_id}

    def info(self) -> dict:
        return {"backend": "mock", "model_id": self._model_id, "supports_custom_labels": True}


class L1DetectionAndValidatorsTests(unittest.TestCase):
    def test_cn_id_iso7064_and_bank_card_luhn_validators(self):
        # Valid 18-digit CN ID (ISO 7064 MOD 11-2 checksum = X)
        self.assertTrue(is_valid_cn_id("11010519491231002X"))
        self.assertTrue(is_valid_cn_id("11010519491231002x"))
        # Wrong check digit, invalid calendar date (Feb 30), invalid province (99), wrong length
        self.assertFalse(is_valid_cn_id("110105194912310021"))
        self.assertFalse(is_valid_cn_id("110105199902301234"))
        self.assertFalse(is_valid_cn_id("99010519491231002X"))
        self.assertFalse(is_valid_cn_id("11010519491231002"))

        # Valid bank cards (Visa & 16/19-digit UnionPay passing Luhn + IIN)
        self.assertTrue(luhn_check("4111111111111111"))
        self.assertTrue(is_valid_bank_card("4111 1111 1111 1111"))
        base18 = "622202020000123456"
        check19 = next(str(d) for d in range(10) if luhn_check(base18 + str(d)))
        self.assertTrue(is_valid_bank_card(base18 + check19))
        self.assertFalse(is_valid_bank_card(base18 + str((int(check19) + 1) % 10)))
        # Construct deterministic valid 16-digit UnionPay (starts with 62) using Luhn
        base15 = "622202020000123"
        check_digit = next(str(d) for d in range(10) if luhn_check(base15 + str(d)))
        valid_unionpay = base15 + check_digit
        invalid_unionpay = base15 + str((int(check_digit) + 1) % 10)
        self.assertTrue(is_valid_bank_card(valid_unionpay))
        self.assertFalse(is_valid_bank_card(invalid_unionpay))
        # Random non-card 16-digit number starting with 99 fails IIN check
        self.assertFalse(is_valid_bank_card("9999123456789012"))

    def test_l1_chinese_and_international_pii_no_false_positives(self):
        engine = PrivacyEngine(mode="mask", hmac_seed="l1-pii-test-seed")
        base15 = "622202020000123"
        valid_card = base15 + next(str(d) for d in range(10) if luhn_check(base15 + str(d)))
        invalid_card = base15 + str((int(valid_card[-1]) + 1) % 10)

        text = (
            f"手机 13800138000，备用 +86 139-1234-5678，时间戳 1700000000123，长订单 138001380001；"
            f"身份证 11010519491231002X，假身份证 110105194912310021；"
            f"银行卡 {valid_card}，错卡号 {invalid_card}；"
            f"邮箱 alice.chen@example.com。"
        )
        spans = engine.detect_text(text)
        by_text = {sp.text: sp.entity_type for sp in spans}

        self.assertEqual(by_text.get("13800138000"), "PII_PHONE")
        self.assertEqual(by_text.get("+86 139-1234-5678"), "PII_PHONE")
        self.assertEqual(by_text.get("11010519491231002X"), "PII_ID")
        self.assertEqual(by_text.get(valid_card), "PII_CARD")
        self.assertEqual(by_text.get("alice.chen@example.com"), "PII_EMAIL")

        # False-positive guards: timestamps, 12-digit IDs, invalid CN ID, invalid Luhn card MUST NOT match!
        self.assertNotIn("1700000000123", by_text)
        self.assertNotIn("138001380001", by_text)
        self.assertNotIn("110105194912310021", by_text)
        self.assertNotIn(invalid_card, by_text)

    def test_l1_gitleaks_secrets_db_urls_private_net_paths_entropy_and_lists(self):
        engine = PrivacyEngine(
            mode="mask",
            hmac_seed="l1-secrets-seed",
            allowlist=["ops@allowed.example", "10.0.0.99"],
            denylist=["星海计划", "ProjectPhoenix"],
        )
        gh_tok = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        aws_key = "AK" + "IA" + "IOSFODNN7EXAMPLE"
        jwt_tok = ".".join((
            "ey" + "JhbGciOiJIUzI1NiJ9",
            "ey" + "JzdWIiOiIxMjM0NTY3ODkwIn0",
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        ))
        db_url = "postgres://admin:S3cr3tPass@db.example.internal:5432/avalon"
        pem = (
            "-----BEGIN " + "PRIVATE KEY-----\n"
            "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj\n"
            "-----END " + "PRIVATE KEY-----"
        )
        high_ent = "Zx9#kP2!mQ7$vL4@nR8&wT5*yB3^cH6"
        self.assertGreater(shannon_entropy(high_ent), 3.8)

        sample = (
            f"gh={gh_tok}\n"
            f"aws={aws_key}\n"
            f"jwt={jwt_tok}\n"
            f"db={db_url}\n"
            f"{pem}\n"
            f"after pem normal text\n"
            f"path=C:\\Users\\alice\\secret\n"
            f"lan=192.168.10.22 loopback=127.0.0.1 host=my-mac.example.local code=threading.local self." "internal\n"
            f"webhook_secret={high_ent}\n"
            f"allow_email=ops@allowed.example allow_ip=10.0.0.99\n"
            f"机密代号：星海计划 与 ProjectPhoenix"
        )
        mask_map: dict[str, str] = {}
        masked, spans = engine.transform_text(sample, mask_map=mask_map)

        # All real secrets & custom denylist terms masked!
        for secret in (gh_tok, aws_key, jwt_tok, db_url, pem, r"C:\Users\alice\secret",
                       "192.168.10.22", "my-mac.example.local", high_ent, "星海计划", "ProjectPhoenix"):
            self.assertNotIn(secret, masked, f"secret leaked: {secret}")

        # Text AFTER PEM block MUST NOT be swallowed!
        self.assertIn("after pem normal text", masked)
        # Loopback 127.0.0.1 and code identifiers `threading.local` / the internal attribute MUST NOT be masked!
        self.assertIn("127.0.0.1", masked)
        self.assertIn("threading.local", masked)
        self.assertIn("self." "internal", masked)
        # Allowlist terms MUST remain untouched!
        self.assertIn("ops@allowed.example", masked)
        self.assertIn("10.0.0.99", masked)
        # Custom denylist items receive semantic `{{PII_CUSTOM_...}}` tag!
        self.assertIn("{{PII_CUSTOM_", masked)
        self.assertTrue(any(sp.entity_type == "PII_CUSTOM" and sp.text == "星海计划" for sp in spans))

    def test_protocol_safe_whitelist_skips_uuid_tool_call_ids_across_all_protocols(self):
        engine = PrivacyEngine(mode="mask", hmac_seed="proto-safe-seed")
        uuid_a = "-".join(("550e8400", "e29b", "41d4", "a716", "446655440000"))
        uuid_b = "-".join(("6ba7b810", "9dad", "11d1", "80b4", "00c04fd430c8"))
        win_path = r"C:\Users\alice\secret"

        # 1. OpenAI Chat payload with UUID tool_call_id & JSON-encoded tool arguments
        chat_payload = {
            "id": uuid_a,
            "model": "smart-pool",
            "messages": [
                {"role": "user", "content": f"打开 {win_path}"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": uuid_a,
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": win_path}, ensure_ascii=False),
                        },
                    }],
                },
                {"role": "tool", "tool_call_id": uuid_a, "name": "read_file", "content": "手机 13800138000"},
            ],
        }
        chat_map: dict[str, str] = {}
        out_chat = engine.scan_payload(chat_payload, session_scope="sess-1", mask_map=chat_map)
        self.assertEqual(out_chat["id"], uuid_a)
        self.assertEqual(out_chat["messages"][1]["tool_calls"][0]["id"], uuid_a)
        self.assertEqual(out_chat["messages"][2]["tool_call_id"], uuid_a)
        self.assertEqual(out_chat["messages"][2]["name"], "read_file")
        # Both user message and JSON-encoded tool_calls.arguments map `C:\Users\alice\secret` to the EXACT SAME token!
        user_tok = PLACEHOLDER_RE.search(out_chat["messages"][0]["content"]).group(0)
        args_obj = json.loads(out_chat["messages"][1]["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(args_obj["path"], user_tok)
        self.assertEqual(chat_map[user_tok], win_path)
        self.assertIn("{{PII_PHONE_", out_chat["messages"][2]["content"])

        # 2. Anthropic Messages payload with UUID tool_use_id
        anth_payload = {
            "model": "claude-sonnet",
            "system": "客服邮箱 support@secret.org",
            "messages": [
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": uuid_b, "name": "lookup", "input": {"phone": "13800138000"}}
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": uuid_b, "content": "ok 13800138000"}
                ]},
            ],
        }
        out_anth = engine.scan_payload(anth_payload, session_scope="sess-1")
        self.assertEqual(out_anth["messages"][0]["content"][0]["id"], uuid_b)
        self.assertEqual(out_anth["messages"][1]["content"][0]["tool_use_id"], uuid_b)
        self.assertIn("{{PII_EMAIL_", out_anth["system"])
        self.assertIn("{{PII_PHONE_", out_anth["messages"][0]["content"][0]["input"]["phone"])
        self.assertIn("{{PII_PHONE_", out_anth["messages"][1]["content"][0]["content"])

        # 3. OpenAI Responses payload with UUID call_id
        resp_payload = {
            "model": "gpt-5",
            "instructions": "联系 13800138000",
            "input": [
                {"type": "function_call", "id": uuid_a, "call_id": uuid_b, "name": "fn", "arguments": '{"email":"a@b.com"}'},
                {"type": "function_call_output", "call_id": uuid_b, "output": "res alice@example.com"},
            ],
        }
        out_resp = engine.scan_payload(resp_payload, session_scope="sess-1")
        self.assertEqual(out_resp["input"][0]["id"], uuid_a)
        self.assertEqual(out_resp["input"][0]["call_id"], uuid_b)
        self.assertEqual(out_resp["input"][1]["call_id"], uuid_b)
        self.assertIn("{{PII_PHONE_", out_resp["instructions"])
        self.assertIn("{{PII_EMAIL_", out_resp["input"][0]["arguments"])
        self.assertIn("{{PII_EMAIL_", out_resp["input"][1]["output"])

        # 4. Gemini payload
        gem_payload = {
            "systemInstruction": {"parts": [{"text": "邮箱 bob@example.com"}]},
            "contents": [
                {"role": "user", "parts": [{"text": "手机号 13800138000"}]},
                {"role": "model", "parts": [{"functionCall": {"id": uuid_a, "name": "read", "args": {"path": win_path}}}]},
            ],
        }
        out_gem = engine.scan_payload(gem_payload, session_scope="sess-1")
        self.assertEqual(out_gem["contents"][1]["parts"][0]["functionCall"]["id"], uuid_a)
        self.assertIn("{{PII_EMAIL_", out_gem["systemInstruction"]["parts"][0]["text"])
        self.assertIn("{{PII_PHONE_", out_gem["contents"][0]["parts"][0]["text"])
        self.assertEqual(out_gem["contents"][1]["parts"][0]["functionCall"]["args"]["path"], user_tok)

    def test_persistent_seed_prompt_cache_stability_and_message_hash_lru_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            seed_file = Path(tmp) / "model-profiles" / "privacy-seed.key"
            mock_l2 = _MockL2Backend(
                spans_fn=lambda txt, _lbls: [
                    PiiSpan(txt.index("张伟"), txt.index("张伟") + 2, "PII_PERSON", "mock_ner", "张伟", 0.96, "l2")
                ] if "张伟" in txt else []
            )
            eng1 = PrivacyEngine(mode="mask", seed_path=seed_file, l2_backend=mock_l2)
            self.assertTrue(seed_file.is_file())

            # Turn 1
            msg_turn1 = "客户张伟的手机是 13800138000"
            out1 = eng1.scan_payload({"messages": [{"role": "user", "content": msg_turn1}]}, session_scope="conv-42")
            self.assertEqual(len(mock_l2.calls), 1)
            self.assertIn("{{PII_PERSON_", out1["messages"][0]["content"])
            self.assertIn("{{PII_PHONE_", out1["messages"][0]["content"])

            # Turn 2 replays Turn 1 history + adds new message: history hits SHA-256 LRU cache (NO extra L2 call)!
            msg_turn2 = "请给张伟发送确认邮件"
            out2 = eng1.scan_payload(
                {"messages": [
                    {"role": "user", "content": msg_turn1},
                    {"role": "user", "content": msg_turn2},
                ]},
                session_scope="conv-42",
            )
            # L2 was called ONLY once for Turn 2 (total 2 calls, NOT 3!)
            self.assertEqual(len(mock_l2.calls), 2)
            self.assertEqual(eng1.status()["cache_hits"], 1)
            # Prompt Cache prefix stability: Turn 1 message string is byte-for-byte IDENTICAL!
            self.assertEqual(out1["messages"][0]["content"], out2["messages"][0]["content"])

            # Across restart (new PrivacyEngine loading the same persisted seed_file), placeholders STAY identical!
            eng2 = PrivacyEngine(mode="mask", seed_path=seed_file, l2_backend=mock_l2)
            out3 = eng2.scan_payload({"messages": [{"role": "user", "content": msg_turn1}]}, session_scope="conv-42")
            self.assertEqual(out1["messages"][0]["content"], out3["messages"][0]["content"])

            # Different session_scope gets distinct placeholder hashes (cross-session isolation).
            out_other = eng2.scan_payload({"messages": [{"role": "user", "content": msg_turn1}]}, session_scope="conv-99")
            self.assertNotEqual(out1["messages"][0]["content"], out_other["messages"][0]["content"])

    def test_l2_backend_fail_open_fail_closed_and_timeout(self):
        # 1. Fail-Open on backend exception degrades cleanly to L1 without crashing.
        failing_l2 = _MockL2Backend(fail_exc=RuntimeError("onnx crash"))
        plugin_open = PrivacyGuardPlugin({
            "mode": "mask",
            "hmac_seed": "fail-mode-seed",
            "l2_backend": failing_l2,
            "fail_mode": "open",
        })
        ctx1 = PluginContext(protocol="chat", requested_model="m")
        _, masked = plugin_open.before_upstream(
            ctx1, {}, {"messages": [{"role": "user", "content": "手机 13800138000"}]}
        )
        self.assertIn("{{PII_PHONE_", masked["messages"][0]["content"])
        st_open = plugin_open.status()
        self.assertEqual(st_open["l2_fallbacks"], 1)
        self.assertEqual(st_open["l2_errors"], 1)

        # 2. Fail-Closed on backend exception raises PluginError(503) to block outbound request.
        plugin_closed = PrivacyGuardPlugin({
            "mode": "mask",
            "hmac_seed": "fail-mode-seed",
            "l2_backend": failing_l2,
            "fail_mode": "closed",
        })
        ctx2 = PluginContext(protocol="chat", requested_model="m")
        with self.assertRaises(PluginError) as err_closed:
            plugin_closed.before_upstream(
                ctx2, {}, {"messages": [{"role": "user", "content": "普通文本"}]}
            )
        self.assertEqual(err_closed.exception.status, 503)

        # 3. Timeout enforcement under Fail-Open and Fail-Closed.
        slow_l2 = _MockL2Backend(delay_s=0.5)
        eng_timeout_open = PrivacyEngine(mode="mask", l2_backend=slow_l2, fail_mode="open", l2_timeout_s=0.05)
        spans = eng_timeout_open.detect_text("联系 13800138000")
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].entity_type, "PII_PHONE")
        self.assertEqual(eng_timeout_open.status()["l2_fallbacks"], 1)

        eng_timeout_closed = PrivacyEngine(mode="mask", l2_backend=slow_l2, fail_mode="closed", l2_timeout_s=0.05)
        with self.assertRaises(PrivacyBackendError):
            eng_timeout_closed.detect_text("联系 13800138000")

    def test_modes_off_redact_block_and_category_toggles(self):
        # mode="off" passes through unchanged.
        p_off = PrivacyGuardPlugin({"mode": "off"})
        ctx_off = PluginContext(protocol="chat", requested_model="m")
        raw = {"messages": [{"role": "user", "content": "13800138000 10.0.1.5"}]}
        _, out_off = p_off.before_upstream(ctx_off, {}, raw)
        self.assertEqual(out_off, raw)

        # mode="redact" replaces with [REDACTED:...] and is idempotent on failover.
        p_red = PrivacyGuardPlugin({"mode": "redact", "categories": {"phone": True, "internal_net": False}})
        ctx_red = PluginContext(protocol="chat", requested_model="m")
        _, out_red = p_red.before_upstream(ctx_red, {}, raw)
        self.assertIn("[REDACTED:PII_PHONE]", out_red["messages"][0]["content"])
        self.assertIn("10.0.1.5", out_red["messages"][0]["content"])
        # Failover hop does not increment hits again.
        _, out_red2 = p_red.before_upstream(ctx_red, {}, raw)
        self.assertNotIn("13800138000", out_red2["messages"][0]["content"])
        self.assertEqual(p_red.status()["hits"], 1)

        # mode="block" raises PluginError(400).
        p_blk = PrivacyGuardPlugin({"mode": "block"})
        with self.assertRaises(PluginError) as err_blk:
            p_blk.before_upstream(PluginContext(protocol="chat", requested_model="m"), {}, raw)
        self.assertEqual(err_blk.exception.status, 400)


class FourProtocolSSEStreamingRestorationTests(unittest.TestCase):
    def test_partial_placeholder_tail_helper_handles_all_tags_and_json_braces(self):
        self.assertEqual(find_partial_placeholder_tail('{"path": "{{SE'), 10)
        self.assertEqual(find_partial_placeholder_tail('hello {{PII_PHONE_1234'), 6)
        self.assertEqual(find_partial_placeholder_tail('hello {{PII_ADDRESS_01234567}'), 6)
        self.assertEqual(find_partial_placeholder_tail('foo{{{'), 4)
        self.assertIsNone(find_partial_placeholder_tail('{"path": "ok"}'))
        self.assertIsNone(find_partial_placeholder_tail('{{NOT_A_TAG_12345678'))

    def test_openai_chat_3chunk_tool_arguments_windows_path_and_quoted_password_interleaved(self):
        win_path = r"C:\Users\alice\secret"
        quoted_pw = 'p@ss"word\nline2'
        plugin = PrivacyGuardPlugin({"unmask_in_tool_calls": True,
            "mode": "mask",
            "hmac_seed": "sse-chat-seed",
            "denylist": [quoted_pw],
        })
        ctx = PluginContext(protocol="chat", requested_model="m", agent="coder")
        _, masked = plugin.before_upstream(
            ctx,
            {},
            {"messages": [{"role": "user", "content": f"path={win_path} pw={quoted_pw}"}]},
        )
        tokens = PLACEHOLDER_RE.findall(masked["messages"][0]["content"])
        self.assertEqual(len(tokens), 2)
        path_tok = next(t for t in tokens if ctx.metadata["privacy_mask_map"][t] == win_path)
        pw_tok = next(t for t in tokens if ctx.metadata["privacy_mask_map"][t] == quoted_pw)

        # Split BOTH placeholders across 3 SSE chunks inside tool_calls[0] and tool_calls[1],
        # interleaved with reasoning_content & content!
        p1, p2, p3 = path_tok[:6], path_tok[6:13], path_tok[13:]
        q1, q2, q3 = pw_tok[:8], pw_tok[8:16], pw_tok[16:]

        frames = [
            {"id": "c1", "choices": [{"index": 0, "delta": {"reasoning_content": "查看 " + p1}}]},
            {"id": "c1", "choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"path":"' + p1}},
                {"index": 1, "id": "call_2", "type": "function", "function": {"name": "auth", "arguments": '{"pw":"' + q1}},
            ]}}]},
            {"id": "c1", "choices": [{"index": 0, "delta": {"reasoning_content": p2 + p3 + "。"}}]},
            {"id": "c1", "choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": p2}},
                {"index": 1, "function": {"arguments": q2}},
            ]}}]},
            {"id": "c1", "choices": [{"index": 0, "delta": {"content": "即将执行"}}]},
            {"id": "c1", "choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": p3 + '"}'}},
                {"index": 1, "function": {"arguments": q3 + '"}'}},
            ]}}]},
            {"id": "c1", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]
        wire = "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames) + "data: [DONE]\n\n"
        restored_sse = _feed_sse(plugin, ctx, wire.encode("utf-8"), step=17)

        parsed = _parse_sse_data_frames(restored_sse)
        reasoning = []
        content = []
        tool_args = {0: [], 1: []}
        for f in parsed:
            delta = f["choices"][0]["delta"]
            if isinstance(delta.get("reasoning_content"), str):
                reasoning.append(delta["reasoning_content"])
            if isinstance(delta.get("content"), str):
                content.append(delta["content"])
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                if isinstance((tc.get("function") or {}).get("arguments"), str):
                    tool_args[idx].append(tc["function"]["arguments"])

        self.assertEqual("".join(reasoning), f"查看 {win_path}。")
        self.assertEqual("".join(content), "即将执行")
        # Both tool_calls JSON strings MUST parse losslessly as valid JSON!
        arg0 = json.loads("".join(tool_args[0]))
        arg1 = json.loads("".join(tool_args[1]))
        self.assertEqual(arg0, {"path": win_path})
        self.assertEqual(arg1, {"pw": quoted_pw})

    def test_anthropic_3chunk_input_json_delta_thinking_and_text_with_block_stop_flush(self):
        win_path = r"C:\Users\alice\secret"
        quoted_pw = 'my"secret\\pass\nend'
        plugin = PrivacyGuardPlugin({"unmask_in_tool_calls": True,
            "mode": "mask",
            "hmac_seed": "sse-anth-seed",
            "denylist": [quoted_pw],
        })
        ctx = PluginContext(protocol="messages", requested_model="claude", agent="claude-cli")
        _, masked = plugin.before_upstream(
            ctx,
            {},
            {"messages": [{"role": "user", "content": f"{win_path} and {quoted_pw}"}]},
        )
        tokens = PLACEHOLDER_RE.findall(masked["messages"][0]["content"])
        path_tok = next(t for t in tokens if ctx.metadata["privacy_mask_map"][t] == win_path)
        pw_tok = next(t for t in tokens if ctx.metadata["privacy_mask_map"][t] == quoted_pw)

        p1, p2, p3 = path_tok[:5], path_tok[5:12], path_tok[12:]
        q1, q2, q3 = pw_tok[:7], pw_tok[7:15], pw_tok[15:]

        events = [
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "path=" + p1}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": p2 + p3 + "{{"}}),
            # Literal trailing `{{` MUST be flushed as a content_block_delta BEFORE content_block_stop!
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tu_1", "name": "run", "input": {}}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path":"' + p1}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": p2}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": p3 + '","pw":"' + q1}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": q2}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": q3 + '"}'}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 1}),
            ("message_stop", {"type": "message_stop"}),
        ]
        wire = "".join(f"event: {ev}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n" for ev, obj in events)
        restored_sse = _feed_sse(plugin, ctx, wire.encode("utf-8"), step=23)

        frames = _parse_sse_data_frames(restored_sse)
        thinking_parts = []
        json_parts = []
        block0_stopped = False
        for f in frames:
            if f.get("type") == "content_block_delta" and f.get("index") == 0:
                self.assertFalse(block0_stopped, "flushed delta must arrive BEFORE content_block_stop")
                thinking_parts.append(f["delta"]["thinking"])
            elif f.get("type") == "content_block_stop" and f.get("index") == 0:
                block0_stopped = True
            elif f.get("type") == "content_block_delta" and f.get("index") == 1:
                json_parts.append(f["delta"]["partial_json"])

        self.assertEqual("".join(thinking_parts), f"path={win_path}{{{{")
        parsed_input = json.loads("".join(json_parts))
        self.assertEqual(parsed_input, {"path": win_path, "pw": quoted_pw})

    def test_openai_responses_and_gemini_sse_and_sync_tool_restoration(self):
        win_path = r"C:\Users\alice\secret"
        plugin = PrivacyGuardPlugin({"unmask_in_tool_calls": True, "mode": "mask", "hmac_seed": "sse-resp-gem-seed"})

        # 1. OpenAI Responses SSE: output_text.delta + function_call_arguments.delta across 3 chunks
        ctx_r = PluginContext(protocol="responses", requested_model="gpt-5", agent="codex")
        _, masked_r = plugin.before_upstream(ctx_r, {}, {"input": f"read {win_path}"})
        tok_r = PLACEHOLDER_RE.search(masked_r["input"]).group(0)
        a, b, c = tok_r[:5], tok_r[5:13], tok_r[13:]

        resp_events = [
            ("response.output_text.delta", {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "打开 " + a}),
            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 1, "item_id": "fc_1", "delta": '{"file":"' + a}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": b + c}),
            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 1, "item_id": "fc_1", "delta": b}),
            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 1, "item_id": "fc_1", "delta": c + '"}'}),
            ("response.function_call_arguments.done", {"type": "response.function_call_arguments.done", "output_index": 1, "item_id": "fc_1", "arguments": '{"file":"' + tok_r + '"}'}),
            ("response.completed", {"type": "response.completed", "response": {"status": "completed", "output": []}}),
        ]
        wire_r = "".join(f"event: {ev}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n" for ev, obj in resp_events)
        out_r = _parse_sse_data_frames(_feed_sse(plugin, ctx_r, wire_r.encode("utf-8"), step=19))
        text_out = "".join(f["delta"] for f in out_r if f.get("type") == "response.output_text.delta")
        fc_delta_str = "".join(f["delta"] for f in out_r if f.get("type") == "response.function_call_arguments.delta")
        fc_done_str = next(f["arguments"] for f in out_r if f.get("type") == "response.function_call_arguments.done")
        self.assertEqual(text_out, f"打开 {win_path}")
        self.assertEqual(json.loads(fc_delta_str), {"file": win_path})
        self.assertEqual(json.loads(fc_done_str), {"file": win_path})

        # 2. Google Gemini SSE: thought + text split across chunks + functionCall.args
        ctx_g = PluginContext(protocol="gemini", requested_model="gemini-2.5", agent="gem")
        _, masked_g = plugin.before_upstream(
            ctx_g, {}, {"contents": [{"role": "user", "parts": [{"text": f"path={win_path}"}]}]}
        )
        tok_g = PLACEHOLDER_RE.search(masked_g["contents"][0]["parts"][0]["text"]).group(0)
        g1, g2, g3 = tok_g[:6], tok_g[6:12], tok_g[12:]
        gem_frames = [
            {"candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": "思考 " + g1, "thought": True}]}}]},
            {"candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": g2 + g3, "thought": True}]}}]},
            {"candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": "结果 " + g1 + g2}]}}]},
            {"candidates": [{"index": 0, "content": {"role": "model", "parts": [
                {"text": g3},
                {"functionCall": {"name": "open", "args": {"path": tok_g}}},
            ]}, "finishReason": "STOP"}]},
        ]
        wire_g = "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in gem_frames)
        out_g = _parse_sse_data_frames(_feed_sse(plugin, ctx_g, wire_g.encode("utf-8"), step=13))
        thoughts = []
        texts = []
        fc_args = None
        for f in out_g:
            for p in f["candidates"][0]["content"]["parts"]:
                if "text" in p:
                    (thoughts if p.get("thought") else texts).append(p["text"])
                if "functionCall" in p:
                    fc_args = p["functionCall"]["args"]
        self.assertEqual("".join(thoughts), f"思考 {win_path}")
        self.assertEqual("".join(texts), f"结果 {win_path}")
        self.assertEqual(fc_args, {"path": win_path})

        # 3. Sync response tool_calls.arguments JSON-string escaping
        sync_res = plugin.after_response(ctx_r, {
            "choices": [{"message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": '{"p":"' + tok_r + '"}'}}],
            }}]
        })
        self.assertEqual(
            json.loads(sync_res["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]),
            {"p": win_path},
        )


class PrivacyModelManagerAndBackendsTests(unittest.TestCase):
    def test_model_manager_catalog_download_sha256_verify_and_delete(self):
        # Verify both Apache-2.0 Chinese lightweight models exist in preset catalog.
        self.assertIn("cheezone-pii-cjk-en-small-int8", PRIVACY_MODEL_CATALOG)
        self.assertIn("gliner2-multi-v1-int8", PRIVACY_MODEL_CATALOG)
        self.assertEqual(PRIVACY_MODEL_CATALOG["cheezone-pii-cjk-en-small-int8"]["license"], "Apache-2.0")
        self.assertTrue(PRIVACY_MODEL_CATALOG["gliner2-multi-v1-int8"]["supports_custom_labels"])

        onnx_bytes = b"FAKE-ONNX-INT8-WEIGHTS-DATA" * 64
        tok_bytes = b'{"version":"1.0","model":{}}'
        cfg_bytes = b'{"id2label":{"0":"O","1":"B-PER"}}'
        expected_onnx_sha = hashlib.sha256(onnx_bytes).hexdigest()

        served_files = {
            "/CheezOne/pii-detector-chinese-japanese-korean-english-small/resolve/main/model_quantized.onnx": onnx_bytes,
            "/CheezOne/pii-detector-chinese-japanese-korean-english-small/resolve/main/tokenizer.json": tok_bytes,
            "/CheezOne/pii-detector-chinese-japanese-korean-english-small/resolve/main/config.json": cfg_bytes,
        }

        class StubHubHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                data = served_files.get(self.path)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = HTTPServer(("127.0.0.1", 0), StubHubHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base_url = f"http://127.0.0.1:{srv.server_port}"

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Valid download with pinned SHA-256 + 404 fallback from `onnx/model_quantized.onnx` -> `model_quantized.onnx`
            custom_cat = {
                "cheezone-pii-cjk-en-small-int8": {
                    **PRIVACY_MODEL_CATALOG["cheezone-pii-cjk-en-small-int8"],
                    "files": [
                        {
                            "filename": "model_quantized.onnx",
                            "remote_candidates": ["onnx/model_quantized.onnx", "model_quantized.onnx"],
                            "sha256": expected_onnx_sha,
                            "required": True,
                        },
                        {"filename": "tokenizer.json", "remote_candidates": ["tokenizer.json"], "sha256": None, "required": True},
                        {"filename": "config.json", "remote_candidates": ["config.json"], "sha256": None, "required": True},
                    ],
                },
                "gliner2-multi-v1-int8": PRIVACY_MODEL_CATALOG["gliner2-multi-v1-int8"],
            }
            mgr = PrivacyModelManager(
                tmp,
                hf_endpoint=base_url,
                catalog=custom_cat,
                allow_loopback_for_test=True,
            )
            st0 = mgr.get_status()
            self.assertTrue(st0["ok"])
            self.assertIn("runtime_available", st0)
            self.assertIn("platform", st0["runtime"])
            self.assertIn("arch", st0["runtime"])
            self.assertEqual(len(st0["models"]), 2)
            self.assertFalse(mgr.is_installed("cheezone-pii-cjk-en-small-int8"))

            res = mgr.start_download("cheezone-pii-cjk-en-small-int8", wait=True)
            self.assertTrue(res["installed"])
            self.assertTrue(res["downloaded"])
            self.assertEqual(res["status"], "installed")
            self.assertEqual(res["progress_pct"], 100.0)
            self.assertEqual(res["progress"], 100.0)
            self.assertEqual(res["files_verified"]["model_quantized.onnx"]["sha256"], expected_onnx_sha)
            self.assertTrue(res["files_verified"]["model_quantized.onnx"]["sha256_verified"])
            # tokenizer.json and config.json had no pinned sha256 or ETag, so overall sha256_verified is honestly False!
            self.assertFalse(res["sha256_verified"])
            self.assertFalse(res["files_verified"]["tokenizer.json"]["sha256_verified"])
            self.assertTrue(mgr.is_installed("cheezone-pii-cjk-en-small-int8"))

            # Delete cleans directory completely.
            del_res = mgr.delete_model("cheezone-pii-cjk-en-small-int8")
            self.assertTrue(del_res["ok"])
            self.assertTrue(del_res["deleted"])
            self.assertFalse(mgr.is_installed("cheezone-pii-cjk-en-small-int8"))

            # 2. SHA-256 mismatch MUST fail cleanly and remove temporary `.part` file!
            bad_cat = {
                "cheezone-pii-cjk-en-small-int8": {
                    **custom_cat["cheezone-pii-cjk-en-small-int8"],
                    "files": [
                        {
                            "filename": "model_quantized.onnx",
                            "revision": "main",
                            "remote_candidates": ["model_quantized.onnx"],
                            "sha256": "0" * 64,
                            "required": True,
                        },
                    ],
                },
            }
            mgr_bad = PrivacyModelManager(
                tmp,
                hf_endpoint=base_url,
                catalog=bad_cat,
                allow_loopback_for_test=True,
            )
            res_bad = mgr_bad.start_download("cheezone-pii-cjk-en-small-int8", wait=True)
            self.assertEqual(res_bad["status"], "error")
            self.assertIn("SHA-256", res_bad["error"])
            self.assertFalse(mgr_bad.is_installed("cheezone-pii-cjk-en-small-int8"))
            self.assertEqual(list((Path(tmp) / "models" / "cheezone-pii-cjk-en-small-int8").glob("*.part")), [])

            # Unknown model_id rejected with ValueError.
            with self.assertRaises(ValueError):
                mgr.start_download("../escape")

    def test_onnx_worker_helpers_and_graceful_missing_dep_diagnostics(self):
        # 1. Boundary trimmer strips code delimiters, quotes, brackets, and trailing newlines.
        s1 = 'user = "张伟",\n'
        trimmed = trim_span_boundaries(s1, 7, len(s1))
        self.assertIsNotNone(trimmed)
        self.assertEqual(s1[trimmed[0]:trimmed[1]], "张伟")

        s2 = '{"addr": "(北京市海淀区中关村)"}'
        t2 = trim_span_boundaries(s2, 9, len(s2) - 1)
        self.assertIsNotNone(t2)
        self.assertEqual(s2[t2[0]:t2[1]], "北京市海淀区中关村")

        # 2. Sliding-window chunking preserves overlap coverage.
        long_text = ("这是一段中文测试文本，包含敏感信息。\n" * 40)
        chunks = chunk_text_with_overlap(long_text, max_chars=200, overlap=32)
        self.assertGreater(len(chunks), 2)
        self.assertEqual(chunks[0][0], 0)
        self.assertEqual(chunks[-1][0] + len(chunks[-1][1]), len(long_text))

        # 3. BIO tag decoder extracts trimmed entity spans.
        sample = '姓名:"李明",\n地址:上海市'
        offsets = [(0, 2), (2, 3), (3, 4), (4, 6), (6, 8), (9, 11), (11, 12), (12, 15)]
        lids = [0, 0, 1, 2, 2, 0, 0, 3]
        scores = [0.99, 0.99, 0.91, 0.95, 0.88, 0.99, 0.99, 0.93]
        id2label = {0: "O", 1: "B-PER", 2: "I-PER", 3: "B-LOC"}
        decoded = decode_bio_entities(sample, offsets, lids, scores, id2label, threshold=0.5)
        self.assertEqual(len(decoded), 2)
        self.assertEqual(sample[decoded[0]["start"]:decoded[0]["end"]], "李明")
        self.assertEqual(decoded[0]["entity_type"], "PII_PERSON")
        self.assertEqual(sample[decoded[1]["start"]:decoded[1]["end"]], "上海市")
        self.assertEqual(decoded[1]["entity_type"], "PII_ADDRESS")

        # 4. Real subprocess execution of `desk/privacy_onnx_worker.py --self-check` outputs structured JSON (no traceback).
        worker_path = Path(__file__).resolve().parent.parent / "desk" / "privacy_onnx_worker.py"
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(worker_path), "--self-check"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        diag = json.loads(proc.stdout.decode("utf-8").strip())
        self.assertIn("ready", diag)
        self.assertIn("code", diag)
        self.assertIn("dependencies", diag)

    def test_onnx_ollama_and_pf_serve_backend_adapters(self):
        # 1. OnnxPiiBackend driving a fake JSON-line worker subprocess + idle auto-reap!
        fake_worker_code = (
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    op = req.get('op', 'detect')\n"
            "    if op == 'health':\n"
            "        print(json.dumps({'id': req.get('id'), 'ok': True, 'ready': True, 'code': 'ready'}), flush=True)\n"
            "    elif op == 'detect':\n"
            "        txt = req.get('text', '')\n"
            "        i = txt.find('\"王芳\",')\n"
            "        spans = [{'start': i, 'end': i + 5, 'entity_type': 'PERSON', 'label': 'PER', 'score': 0.97}] if i >= 0 else []\n"
            "        print(json.dumps({'id': req.get('id'), 'ok': True, 'spans': spans}), flush=True)\n"
        )
        onnx_be = OnnxPiiBackend(
            model_id="cheezone-pii-cjk-en-small-int8",
            worker_command=[sys.executable, "-X", "utf8", "-c", fake_worker_code],
            timeout_s=3.0,
            idle_timeout_s=0.15,
        )
        self.addCleanup(onnx_be.close)
        self.assertTrue(onnx_be.health()["ok"])
        spans = onnx_be.detect('name = "王芳", role = admin')
        self.assertEqual(len(spans), 1)
        # Code delimiters `"` and `,` were trimmed cleanly!
        self.assertEqual(spans[0].text, "王芳")
        self.assertEqual(spans[0].entity_type, "PII_PERSON")
        # Wait past idle_timeout_s and confirm worker subprocess was automatically reaped!
        time.sleep(0.35)
        self.assertFalse(onnx_be._client.is_running)

        # 2. OllamaPiiBackend rejects non-loopback URLs and parses loopback /api/chat JSON entities.
        with self.assertRaises(ValueError):
            OllamaPiiBackend(base_url="https://remote-ollama.example.com")

        class StubOllamaHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                raw = json.dumps({"models": [{"name": "qwen2.5:1.5b"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                out = {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({
                            "entities": [
                                {"text": "赵敏", "type": "PERSON"},
                                {"text": "杭州西湖区文三路90号", "type": "ADDRESS"},
                            ]
                        }, ensure_ascii=False),
                    }
                }
                raw = json.dumps(out, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        ollama_srv = HTTPServer(("127.0.0.1", 0), StubOllamaHandler)
        ot = threading.Thread(target=ollama_srv.serve_forever, daemon=True)
        ot.start()
        self.addCleanup(ollama_srv.server_close)
        self.addCleanup(ollama_srv.shutdown)

        ollama_be = OllamaPiiBackend(base_url=f"http://127.0.0.1:{ollama_srv.server_port}", model="qwen2.5:1.5b")
        oh = ollama_be.health()
        self.assertTrue(oh["ok"])
        self.assertTrue(oh["model_available"])
        o_spans = ollama_be.detect("收件人赵敏，地址杭州西湖区文三路90号")
        self.assertEqual([(s.text, s.entity_type) for s in o_spans], [
            ("赵敏", "PII_PERSON"),
            ("杭州西湖区文三路90号", "PII_ADDRESS"),
        ])

        # 3. PfServePiiBackend driving a fake pf-serve JSON-line subprocess.
        fake_pf_code = (
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    txt = req.get('text', '')\n"
            "    i = txt.find('陈晨')\n"
            "    ents = [{'start': i, 'end': i + 2, 'label': 'PERSON', 'score': 0.92}] if i >= 0 else []\n"
            "    print(json.dumps({'entities': ents}), flush=True)\n"
        )
        pf_be = PfServePiiBackend(
            worker_command=[sys.executable, "-X", "utf8", "-c", fake_pf_code],
            timeout_s=3.0,
        )
        self.addCleanup(pf_be.close)
        pf_spans = pf_be.detect("联系人陈晨已确认")
        self.assertEqual(len(pf_spans), 1)
        self.assertEqual(pf_spans[0].text, "陈晨")
        self.assertEqual(pf_spans[0].entity_type, "PII_PERSON")

    def test_ssrf_endpoint_allowlist_and_redirect_downgrade_blocking(self):
        # Official HuggingFace endpoints over HTTPS are permitted.
        self.assertEqual(_validate_download_base_url("https://huggingface.co/"), "https://huggingface.co")
        self.assertEqual(_validate_download_base_url("https://hf-mirror.com"), "https://hf-mirror.com")

        # Default mode strictly blocks arbitrary hosts, cloud metadata IPs, private IPs, and loopback HTTP/HTTPS.
        for bad_url in (
            "https://evil.example",
            "https://169.254.169.254",
            "http://169.254.169.254/latest/meta-data",
            "https://10.0.0.1",
            "https://192.168.1.5",
            "http://127.0.0.1:8765",
            "http://localhost:8765",
            "https://127.0.0.1:8443",
            "https://[::1]:8443",
            "https://user:pass@huggingface.co",
            "https://:@huggingface.co",
            "https://huggingface.co:8443",
            "https://huggingface.co/arbitrary/prefix",
            "https://huggingface.co?foo=bar",
            "https://huggingface.co\\evil",
            "https://huggingface.co\r\n",
        ):
            with self.assertRaises(ValueError, msg=f"should reject {bad_url}"):
                _validate_download_base_url(bad_url)

        # Loopback HTTP only allowed when explicit test switch is enabled.
        self.assertEqual(
            _validate_download_base_url("http://127.0.0.1:9999", allow_loopback_for_test=True),
            "http://127.0.0.1:9999",
        )
        with self.assertRaises(ValueError):
            _validate_download_base_url("https://169.254.169.254", allow_loopback_for_test=True)

        with tempfile.TemporaryDirectory() as tmp:
            mgr = PrivacyModelManager(tmp)
            with self.assertRaises(ValueError):
                mgr.start_download("cheezone-pii-cjk-en-small-int8", hf_endpoint="http://127.0.0.1:8765")
            with self.assertRaises(ValueError):
                mgr.start_download("cheezone-pii-cjk-en-small-int8", hf_endpoint="https://evil.example")

        # Redirect handler blocks HTTPS->HTTP downgrades and redirects to private/loopback/metadata hosts.
        handler = _SafeHttpsRedirectHandler(allow_loopback_for_test=False)
        req_https = urlrequest.Request("https://huggingface.co/repo/resolve/main/model.onnx")
        hdrs = Message()
        for bad_redirect in (
            "http://cdn-lfs.huggingface.co/file",
            "http://127.0.0.1:8765/api/secret",
            "https://127.0.0.1/file",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.1.2.3/internal",
            "https://100.64.0.1/cgnat",
            "https://192.168.0.2/internal",
            "https://[::1]/loopback",
            "https://[::ffff:127.0.0.1]/mapped",
            "https://metadata.google.internal/computeMetadata/v1/",
            "https://example.local/file",
            "https://:@cdn-lfs.hf.co/blob/1",
            "https://cdn-lfs.hf.co\\evil",
        ):
            with self.assertRaises(urlerror.URLError, msg=f"redirect must block {bad_redirect}"):
                handler.redirect_request(req_https, None, 302, "Found", hdrs, bad_redirect)

        # DNS resolving to private/CGNAT IP on redirect MUST also be blocked!
        for private_dns_ip in ("10.0.0.5", "100.64.1.2", "169.254.169.254"):
            with patch(
                "desk.privacy_models.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", (private_dns_ip, 0))],
            ):
                with self.assertRaises(urlerror.URLError, msg=f"DNS {private_dns_ip} must be blocked"):
                    handler.redirect_request(
                        req_https, None, 302, "Found", hdrs, "https://rebind.example.com/blob"
                    )

        # Even with allow_loopback_for_test=True, HTTPS -> HTTP loopback downgrade is STILL forbidden!
        test_handler = _SafeHttpsRedirectHandler(allow_loopback_for_test=True)
        with self.assertRaises(urlerror.URLError):
            test_handler.redirect_request(req_https, None, 302, "Found", hdrs, "http://127.0.0.1:8765/api")

        # Valid HTTPS -> HTTPS public CDN redirect passes and captures HF X-Linked-Etag SHA-256.
        sha_hex = "a" * 64
        redirect_hdrs = Message()
        redirect_hdrs["X-Linked-Etag"] = f'"{sha_hex}"'
        fake_public_addr = [(2, 1, 6, "", ("93.184.216.34", 0))]
        with patch("desk.privacy_models.socket.getaddrinfo", return_value=fake_public_addr):
            next_req = handler.redirect_request(
                req_https, None, 302, "Found", redirect_hdrs, "https://cdn-lfs.hf.co/blob/123"
            )
        self.assertEqual(next_req.full_url, "https://cdn-lfs.hf.co/blob/123")
        self.assertEqual(handler.captured_etag_sha256, sha_hex)

    def test_require_sha256_and_remote_etag_verification_and_revision_pinning(self):
        # Catalog files carry explicit revision fields.
        for spec in PRIVACY_MODEL_CATALOG.values():
            self.assertTrue(spec.get("revision"))
            for fdesc in spec["files"]:
                self.assertTrue(fdesc.get("revision"))

        data_ok = b"VERIFIED-ETAG-ONNX-BYTES" * 16
        sha_ok = hashlib.sha256(data_ok).hexdigest()
        rev_tag = "v1.0.0-pinned"
        routes = {
            f"/CheezOne/demo/resolve/{rev_tag}/model.onnx": (data_ok, f'"{sha_ok}"'),
            f"/CheezOne/demo/resolve/{rev_tag}/bad_etag.onnx": (data_ok, f'"{"f" * 64}"'),
            f"/CheezOne/demo/resolve/{rev_tag}/no_etag.onnx": (data_ok, None),
        }

        class EtagHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                entry = routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body, etag = entry
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                if etag:
                    self.send_header("X-Linked-Etag", etag)
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(("127.0.0.1", 0), EtagHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base_url = f"http://127.0.0.1:{srv.server_port}"

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Valid X-Linked-Etag verifies SHA-256 and marks sha256_verified=True.
            cat_ok = {
                "demo-ok": {
                    "id": "demo-ok", "name": "Demo", "repo_id": "CheezOne/demo", "revision": rev_tag,
                    "license": "Apache-2.0", "size_mb": 1, "engine": "onnx-token-classification",
                    "supported": True, "experimental": False,
                    "files": [{"filename": "model.onnx", "revision": rev_tag, "remote_candidates": ["model.onnx"], "sha256": None, "required": True}],
                },
                "demo-bad-etag": {
                    "id": "demo-bad-etag", "name": "DemoBad", "repo_id": "CheezOne/demo", "revision": rev_tag,
                    "license": "Apache-2.0", "size_mb": 1, "engine": "onnx-token-classification",
                    "supported": True, "experimental": False,
                    "files": [{"filename": "model.onnx", "revision": rev_tag, "remote_candidates": ["bad_etag.onnx"], "sha256": None, "required": True}],
                },
                "demo-no-etag": {
                    "id": "demo-no-etag", "name": "DemoNoEtag", "repo_id": "CheezOne/demo", "revision": rev_tag,
                    "license": "Apache-2.0", "size_mb": 1, "engine": "onnx-token-classification",
                    "supported": True, "experimental": False,
                    "files": [{"filename": "model.onnx", "revision": rev_tag, "remote_candidates": ["no_etag.onnx"], "sha256": None, "required": True}],
                },
            }
            mgr = PrivacyModelManager(
                tmp, hf_endpoint=base_url, catalog=cat_ok, allow_loopback_for_test=True, require_sha256=True
            )
            r_ok = mgr.start_download("demo-ok", wait=True)
            self.assertEqual(r_ok["status"], "installed")
            self.assertTrue(r_ok["sha256_verified"])
            self.assertEqual(r_ok["files_verified"]["model.onnx"]["verification_source"], "remote_etag")
            self.assertEqual(r_ok["files_verified"]["model.onnx"]["revision"], rev_tag)

            # 2. Mismatched X-Linked-Etag MUST reject and clean .part!
            r_bad = mgr.start_download("demo-bad-etag", wait=True)
            self.assertEqual(r_bad["status"], "error")
            self.assertIn("ETag SHA-256", r_bad["error"])
            self.assertFalse(mgr.is_installed("demo-bad-etag"))
            self.assertEqual(list((Path(tmp) / "models" / "demo-bad-etag").glob("*.part")), [])

            # 3. Missing catalog sha256 AND missing remote ETag fails under require_sha256=True.
            r_no = mgr.start_download("demo-no-etag", wait=True)
            self.assertEqual(r_no["status"], "error")
            self.assertIn("required", r_no["error"])
            self.assertFalse(mgr.is_installed("demo-no-etag"))

    def test_gliner2_honest_marking_and_refusal_in_catalog_backend_and_worker(self):
        spec = PRIVACY_MODEL_CATALOG["gliner2-multi-v1-int8"]
        self.assertIs(spec["supported"], False)
        self.assertIs(spec["experimental"], True)
        self.assertEqual(spec["unsupported_reason"], GLINER2_UNSUPPORTED_REASON)

        with tempfile.TemporaryDirectory() as tmp:
            mgr = PrivacyModelManager(tmp)
            view = mgr.get_model("gliner2-multi-v1-int8")
            self.assertFalse(view["supported"])
            self.assertTrue(view["experimental"])
            self.assertEqual(view["unsupported_reason"], GLINER2_UNSUPPORTED_REASON)
            with self.assertRaises(ValueError) as dl_err:
                mgr.start_download("gliner2-multi-v1-int8")
            self.assertIn("GLiNER2", str(dl_err.exception))

        with self.assertRaises(ValueError) as be_err:
            OnnxPiiBackend(model_id="gliner2-multi-v1-int8")
        self.assertIn("GLiNER2", str(be_err.exception))

        with self.assertRaises(ValueError) as fac_err:
            create_pii_backend("onnx", {"model_id": "gliner2-multi-v1-int8"})
        self.assertIn("GLiNER2", str(fac_err.exception))

        # create_pii_backend forbids pf_serve_model / model_path unless allow_command_overrides=True.
        for bad_opt in ({"pf_serve_model": "/tmp/evil.gguf"}, {"model_path": "/tmp/evil.gguf"}):
            with self.assertRaises(ValueError):
                create_pii_backend("pf_serve", bad_opt)

        # Direct worker self-check also honestly reports unsupported_model_architecture!
        worker_path = Path(__file__).resolve().parent.parent / "desk" / "privacy_onnx_worker.py"
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(worker_path), "--model-id", "gliner2-multi-v1-int8", "--self-check"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        diag = json.loads(proc.stdout.decode("utf-8").strip())
        self.assertFalse(diag["ready"])
        self.assertEqual(diag["code"], "unsupported_model_architecture")
        self.assertIn("GLiNER2", diag["error"])

    def test_worker_start_new_session_and_macos_runtime_certifi_and_pf_serve_which(self):
        # 1. _JsonLineWorkerClient passes start_new_session=(os.name != "nt") to subprocess.Popen.
        for fake_os_name, expected_session in (("posix", True), ("nt", False)):
            recorded_kwargs = {}

            class _FakeProc:
                def __init__(self):
                    import io as _io
                    self.stdin = _io.BytesIO()
                    self.stdout = _io.BytesIO()

                def poll(self):
                    return 0

                def wait(self, timeout=None):
                    return 0

            def _fake_popen(cmd, **kwargs):
                recorded_kwargs.update(kwargs)
                return _FakeProc()

            with patch("desk.privacy_models.os.name", fake_os_name), \
                 patch("desk.privacy_models.subprocess.Popen", side_effect=_fake_popen), \
                 patch("desk.privacy_models.terminate_process_tree"):
                client = _JsonLineWorkerClient(["echo", "hi"], idle_timeout_s=10.0)
                with client._lock:
                    client._ensure_started_locked()
                client.close()
            self.assertEqual(recorded_kwargs.get("start_new_session"), expected_session)

        # 2. check_runtime outputs platform/arch and gives Intel Mac guidance on darwin x86_64.
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PrivacyModelManager(tmp)
            with patch("desk.privacy_models.sys.platform", "darwin"), \
                 patch("desk.privacy_models.platform.machine", return_value="x86_64"), \
                 patch("desk.privacy_models._probe_python_onnx_runtime", return_value={"onnxruntime": False, "tokenizers": False, "numpy": False}):
                rt = mgr.check_runtime(force_refresh=True)
            self.assertEqual(rt["platform"], "darwin")
            self.assertEqual(rt["arch"], "x86_64")
            self.assertIn("onnxruntime<1.20", rt["hint"])
            self.assertIn("3.12", rt["hint"])
            self.assertIn("Ollama", rt["hint"])

        # 3. _build_ssl_context uses certifi.where() fallback on macOS.
        with tempfile.TemporaryDirectory() as tmp:
            fake_ca = Path(tmp) / "cacert.pem"
            fake_ca.write_text("dummy", encoding="utf-8")
            fake_certifi = SimpleNamespace(where=lambda: str(fake_ca))
            seen_cafile = []
            real_create = __import__("ssl").create_default_context

            def _spy_ctx(*args, **kwargs):
                if "cafile" in kwargs:
                    seen_cafile.append(kwargs["cafile"])
                    return real_create()
                return real_create()

            with patch.dict(os.environ, {}, clear=False), \
                 patch("desk.privacy_models.sys.platform", "darwin"), \
                 patch.dict(sys.modules, {"certifi": fake_certifi}), \
                 patch("desk.privacy_models.ssl.create_default_context", side_effect=_spy_ctx):
                os.environ.pop("SSL_CERT_FILE", None)
                os.environ.pop("SSL_CERT_DIR", None)
                _build_ssl_context()
            self.assertEqual(seen_cafile, [str(fake_ca)])

        # 4. PfServePiiBackend._binary_available & detect() resolve Homebrew PATH via which_cross_platform.
        pf = PfServePiiBackend(binary_path="pf-serve")
        self.addCleanup(pf.close)
        with patch("desk.privacy_models.which_cross_platform", return_value="/opt/homebrew/bin/pf-serve") as mock_which:
            self.assertTrue(pf._binary_available())
            mock_which.assert_called_with("pf-serve")
            with patch.object(pf._client, "request", return_value={"entities": []}):
                self.assertEqual(pf.detect("测试文本"), [])
            self.assertEqual(pf._client._command[0], "/opt/homebrew/bin/pf-serve")

    def test_delete_model_refuses_rmtree_while_download_thread_alive_and_is_installed_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PrivacyModelManager(tmp)
            model_id = "cheezone-pii-cjk-en-small-int8"
            mdir = mgr.model_dir(model_id)
            mdir.mkdir(parents=True, exist_ok=True)
            (mdir / "model_quantized.onnx").write_bytes(b"onnx-data")
            (mdir / "tokenizer.json").write_text("{}", encoding="utf-8")
            (mdir / "config.json").write_text("{}", encoding="utf-8")
            (mdir / "manifest.json").write_text(json.dumps({"model_id": model_id}), encoding="utf-8")
            self.assertTrue(mgr.is_installed(model_id))

            # 1. Active download thread that ignores cancel longer than join_timeout_s MUST block deletion!
            gate = threading.Event()
            started = threading.Event()

            def _stuck_download():
                started.set()
                gate.wait(timeout=5.0)

            stuck_thread = threading.Thread(target=_stuck_download, daemon=True)
            stuck_thread.start()
            started.wait(timeout=2.0)
            with mgr._lock:
                mgr._threads[model_id] = stuck_thread
                mgr._cancel_events[model_id] = threading.Event()
                mgr._downloads[model_id] = {"status": "downloading"}

            res_busy = mgr.delete_model(model_id, join_timeout_s=0.05)
            self.assertFalse(res_busy["ok"])
            self.assertFalse(res_busy["deleted"])
            self.assertEqual(res_busy["error"], "downloading_still_cancelling")
            self.assertTrue(mdir.exists(), "directory must NOT be deleted while worker thread is alive")

            # Release thread, clean up tracking, and verify deletion now succeeds.
            gate.set()
            stuck_thread.join(timeout=2.0)
            with mgr._lock:
                mgr._threads.pop(model_id, None)
                mgr._cancel_events.pop(model_id, None)

            # 2. is_installed() MUST reject symlink model directory or symlink model files!
            orig_is_symlink = Path.is_symlink

            def _fake_file_symlink(path_self):
                if path_self.name == "model_quantized.onnx":
                    return True
                return orig_is_symlink(path_self)

            with patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_file_symlink):
                self.assertFalse(mgr.is_installed(model_id))

            def _fake_dir_symlink(path_self):
                if path_self == mdir:
                    return True
                return orig_is_symlink(path_self)

            with patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_dir_symlink):
                self.assertFalse(mgr.is_installed(model_id))

            # Once no symlinks and thread stopped, delete_model succeeds cleanly.
            res_ok = mgr.delete_model(model_id)
            self.assertTrue(res_ok["ok"])
            self.assertTrue(res_ok["deleted"])
            self.assertFalse(mdir.exists())

    def test_privacy_engine_seed_symlink_race_bounded_executor_and_reapply_placeholder_safety(self):
        # 1. load_or_create_seed rejects symlinks and is race-free on cold start.
        with tempfile.TemporaryDirectory() as tmp:
            seed_path = Path(tmp) / "model-profiles" / "privacy-seed.key"
            orig_is_symlink = Path.is_symlink
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == seed_path else orig_is_symlink(p),
            ):
                with self.assertRaises(ValueError):
                    load_or_create_seed(seed_path)

            # Parent directory symlink (model-profiles) MUST also be rejected!
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == seed_path.parent else orig_is_symlink(p),
            ):
                with self.assertRaises(ValueError):
                    load_or_create_seed(seed_path)

            # Concurrent cold-start racers must all observe the EXACT same seed!
            barrier = threading.Barrier(6)
            seeds: list[bytes] = []
            seed_lock = threading.Lock()

            def _race():
                barrier.wait(timeout=5.0)
                s = load_or_create_seed(seed_path)
                with seed_lock:
                    seeds.append(s)

            threads = [threading.Thread(target=_race) for _ in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)
            self.assertEqual(len(seeds), 6)
            self.assertEqual(len(set(seeds)), 1)

        # 2. _run_with_timeout uses bounded ThreadPoolExecutor(max_workers=2) even under concurrent timeout bursts.
        val = _run_with_timeout(lambda: 42, 1.0)
        self.assertEqual(val, 42)
        burst_gate = threading.Event()
        timeout_count = 0
        for _ in range(4):
            try:
                _run_with_timeout(lambda: burst_gate.wait(timeout=0.4), 0.02)
            except TimeoutError:
                timeout_count += 1
        self.assertEqual(timeout_count, 4)
        l2_threads = [t for t in threading.enumerate() if t.name.startswith("privacy-l2")]
        self.assertLessEqual(len(l2_threads), 2)
        burst_gate.set()
        self.assertEqual(_run_with_timeout(lambda: 99, 1.0), 99)

        # 3. reapply_replacements skips existing {{SECRET_...}}/{{PII_*_...}} placeholders even with short denylist terms.
        eng = PrivacyEngine(mode="mask", hmac_seed="reapply-safety-seed", denylist=["SECRET", "PHONE"])
        existing_secret_ph = "{{SECRET_01234567}}"
        existing_phone_ph = "{{PII_PHONE_abcdef12}}"
        replacements = {
            "SECRET": "{{PII_CUSTOM_11111111}}",
            "PHONE": "{{PII_CUSTOM_22222222}}",
            "sk-" + "x" * 20: existing_secret_ph,
        }
        payload = {
            "messages": [
                {
                    "role": "user",
                    "content": f"keep {existing_secret_ph} and {existing_phone_ph}, mask SECRET and PHONE and {'sk-' + 'x' * 20}",
                }
            ]
        }
        reapplied = eng.reapply_replacements(payload, replacements)
        text_out = reapplied["messages"][0]["content"]
        self.assertIn(existing_secret_ph, text_out)
        self.assertIn(existing_phone_ph, text_out)
        self.assertIn("{{PII_CUSTOM_11111111}}", text_out)
        self.assertIn("{{PII_CUSTOM_22222222}}", text_out)
        self.assertNotIn("{{{{", text_out)
        self.assertEqual(text_out.count(existing_secret_ph), 2)


if __name__ == "__main__":
    unittest.main()
