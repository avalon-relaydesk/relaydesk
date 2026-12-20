"""Compliance, BYOK positioning, experimental bridge gating, local scan toggle, and Three-Tier IP tests."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from desk import allowances, discussion, magpie_binding, pages_bridge, worker
from desk.allowances import AllowancesEngine
from desk.codex_reader import CodexReadError
from desk.model_config import pool_template
from desk.model_gateway import Gateway
from desk.store import Fault
from probes import publication_check
from scripts import build_foss_bundle

REPO_ROOT = Path(__file__).resolve().parents[1]


class ComplianceDocsAndMetadataTests(unittest.TestCase):
    def test_gateway_is_a_local_byok_reverse_proxy_with_provider_limits(self) -> None:
        gateway_doc = (REPO_ROOT / "docs" / "model-gateway.md").read_text(encoding="utf-8")
        for forbidden in ("wb2api", "coding_proxy", "new-api", "holtwood-projects"):
            self.assertNotIn(forbidden, gateway_doc, f"High-risk reference {forbidden} must be removed")
        for required_std in (
            "https://api.openai.com/v1",
            "https://api.anthropic.com/v1",
            "https://generativelanguage.googleapis.com/v1beta",
            "Ollama",
            "vLLM",
        ):
            self.assertIn(required_std, gateway_doc)

        owned_files = (
            "README.md",
            "README.zh-CN.md",
            "docs/model-gateway.md",
            "docs/architecture.md",
            "docs/oss-licenses-manifest.md",
            "desk/model_config.py",
            "web/command-palette.js",
            "web/saber.js",
            "web/saber-stage.js",
        )
        for rel in owned_files:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            if rel in {"README.md", "README.zh-CN.md", "docs/model-gateway.md"}:
                self.assertIn("BYOK", text)
                self.assertRegex(text, r"(?i)reverse[ -]proxy|反向代理")
                self.assertRegex(text, r"(?i)\b(?:no|not|never)\b[^.\n]{0,55}\bhost(?:ed|s)?\b|不[^。；\n]{0,24}托管")
                self.assertRegex(text, r"(?i)\b(?:no|not|never|cannot)\b[^.\n]{0,70}\bbypass\b|不[^。；\n]{0,24}绕过")
                self.assertNotRegex(
                    text, r"(?i)Avalon\s*(?:hosts models|provides a hosted|bypasses subscriptions|托管模型|支持绕过订阅)"
                )
            else:
                self.assertNotIn("反代", text, rel)
                self.assertNotIn("reverse-proxy", text.lower(), rel)
            for forbidden in ("Magpie-parity", "magpie-parity"):
                self.assertNotIn(forbidden, text, f"Forbidden wording {forbidden!r} found in {rel}")

        for js_rel in ("web/command-palette.js", "web/saber.js", "web/saber-stage.js"):
            js_path = REPO_ROOT / js_rel
            js_text = js_path.read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", js_text)
            self.assertNotIn("insertAdjacentHTML", js_text)
            proc = subprocess.run(
                ["node", "--check", str(js_path)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_brand_manifest_cleaned_of_living_artist_names_and_omits_unlicensed_originals(self) -> None:
        manifest_path = REPO_ROOT / "assets" / "brand" / "avalon" / "asset-manifest.json"
        raw_manifest = manifest_path.read_text(encoding="utf-8")
        self.assertNotIn("Yoneyama", raw_manifest)
        self.assertNotIn("yoneyama", raw_manifest.lower())

        stage_js = (REPO_ROOT / "web" / "saber-stage.js").read_text(encoding="utf-8")
        self.assertNotIn("Yoneyama", stage_js)
        self.assertNotIn("yoneyama", stage_js.lower())

        manifest = json.loads(raw_manifest)
        self.assertEqual(manifest["distribution"], "community-source")
        self.assertFalse(list((REPO_ROOT / "assets/brand/avalon").rglob("*.webp")))
        self.assertIn("knight", {it["scene_key"] for it in manifest["procedural_fallback_scenes"]})
        for section, expected in (("character_assets", 19), ("scene_assets", 4), ("mascot_assets", 25)):
            self.assertEqual(len(manifest[section]), expected)
            for entry in manifest[section]:
                self.assertTrue(entry["optional_local_asset"])
                self.assertIs(entry["distributed"], False)
                self.assertFalse((REPO_ROOT / entry["path"]).exists())
                self.assertIn("Not distributed", entry["license"])
        self.assertEqual(len(manifest["symbols"]), 4)
        for entry in manifest["symbols"]:
            self.assertEqual(entry["license"], "AGPL-3.0-or-later")
            svg = (REPO_ROOT / entry["path"]).read_text(encoding="utf-8")
            self.assertIn("<svg", svg)
            self.assertNotIn("Star Ring", svg)
            self.assertNotIn("<script", svg)

    def test_optional_logo_matches_manifest_and_rejects_hidden_metadata(self) -> None:
        manifest = json.loads((REPO_ROOT / build_foss_bundle.MANIFEST_REL).read_text(encoding="utf-8"))
        path = "assets/brand/avalon/identity/logo/avalon.png"
        self.assertEqual([icon["path"] for icon in manifest["project_icons"]], [path])
        icon = manifest["project_icons"][0]
        self.assertIs(icon["optional_local_asset"], True)
        self.assertEqual(icon["web_url"], "/brand/avalon.png")
        self.assertEqual(icon["license"], "LicenseRef-Avalon-Logo")
        file = REPO_ROOT / path
        self.assertFalse(file.is_symlink())
        raw = file.read_bytes()
        self.assertEqual(len(raw), icon["bytes"])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), icon["sha256"])
        check = publication_check.check_whitelisted_brand_asset
        self.assertEqual(check(path, raw, {path: icon}), set())
        self.assertTrue(check(path, raw, {path: icon}, foss_mode=True))
        self.assertTrue(check(path, raw, {path: {**icon, "license": "AGPL-3.0-or-later"}}))
        self.assertTrue(publication_check.validate_project_icon(raw + b"unexpected trailing bytes"))

    def test_foss_zip_excludes_logo_and_cleans_both_readmes_without_editing_source(self) -> None:
        source_docs = {name: (REPO_ROOT / name).read_bytes() for name in ("README.md", "README.zh-CN.md")}
        icon = "assets/brand/avalon/identity/logo/avalon.png"
        manifest = build_foss_bundle.MANIFEST_REL.as_posix()
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "avalon-foss.zip"
            result = build_foss_bundle.build_foss_bundle(REPO_ROOT, archive)
            self.assertTrue(result["ok"], result)
            directory = Path(tmp) / "neutral"
            self.assertTrue(build_foss_bundle.build_foss_bundle(REPO_ROOT, directory)["ok"])
            with zipfile.ZipFile(archive) as bundle:
                self.assertNotIn(icon, bundle.namelist())
                self.assertIn("assets/brand/avalon/identity/logo/avalon-star.svg", bundle.namelist())
                self.assertNotIn("project_icons", json.loads(bundle.read(manifest)))
                for guide in ("docs/agent-quickstart.md", "docs/vision.md", "docs/model-gateway.md",
                              "tests/test_handoff_ledger.py", "tests/test_plugin_contract.py"):
                    self.assertEqual(bundle.read(guide), (REPO_ROOT / guide).read_bytes())
                    self.assertEqual((directory / guide).read_bytes(), bundle.read(guide))
                for name, raw in source_docs.items():
                    self.assertEqual((REPO_ROOT / name).read_bytes(), raw)
                    expected = b"".join(
                        line for line in raw.splitlines(keepends=True)
                        if not (b"<img" in line and b"avalon.png" in line)
                    )
                    self.assertNotEqual(expected, raw)
                    self.assertEqual(bundle.read(name), expected)
                    self.assertEqual((directory / name).read_bytes(), expected)
            (directory / "README.md").write_bytes(source_docs["README.md"])
            self.assertFalse(build_foss_bundle.verify_foss_bundle(directory)["ok"])
            # Reintroduce one violation at a time to exercise the independent audit.
            neutral = json.dumps({"foss_mode": True})
            for name, payload in (
                (icon, b"omitted artwork"),
                (manifest, json.dumps({"foss_mode": True, "project_icons": [{"path": icon}]})),
                ("README.md", b'<img src="' + icon.encode() + b'">'),
                ("README.zh-CN.md", b'<img src="' + icon.encode() + b'">'),
            ):
                with self.subTest(name=name):
                    with zipfile.ZipFile(archive, "w") as bundle:
                        bundle.writestr("LICENSE", "AGPL-3.0-or-later")
                        if name != manifest:
                            bundle.writestr(manifest, neutral)
                        bundle.writestr(name, payload)
                    self.assertFalse(build_foss_bundle.verify_foss_bundle(archive)["ok"])

    def test_legal_trademark_notice_and_source_edition_docs_complete(self) -> None:
        required_docs = (
            "LEGAL_AND_COMPLIANCE.md",
            "TRADEMARK_POLICY.md",
            "NOTICE",
            "README.md",
            "assets/brand/avalon/ASSETS_LICENSE.md",
            "assets/brand/avalon/guidelines/ip-usage-guidelines.md",
        )
        texts = {}
        for rel in required_docs:
            p = REPO_ROOT / rel
            self.assertTrue(p.is_file(), f"Missing required compliance doc: {rel}")
            texts[rel] = p.read_text(encoding="utf-8")

        asset = texts["assets/brand/avalon/ASSETS_LICENSE.md"]
        for token in ("GNU AGPL-3.0", "AVALON_BRAND_ASSETS=minimal", "CC BY-NC-SA 4.0",
                      "SIL OPEN FONT LICENSE", "No new license to omitted assets"):
            self.assertIn(token, asset)
        for rel in ("TRADEMARK_POLICY.md", "assets/brand/avalon/guidelines/ip-usage-guidelines.md"):
            self.assertIn("No Trademark Grant", texts[rel])
            self.assertIn("identity/**", texts[rel])
        for rel in ("NOTICE", "assets/brand/avalon/ASSETS_LICENSE.md"):
            self.assertIn("LicenseRef-Avalon-Logo", texts[rel])
        self.assertTrue((REPO_ROOT / "LICENSES/LicenseRef-Avalon-Logo.txt").is_file())
        self.assertFalse((REPO_ROOT / ".github/FUNDING.yml").exists())
        for form in ("docs/CLA.md", "docs/CCLA.md"):
            terms = (REPO_ROOT / form).read_text(encoding="utf-8")
            self.assertIn("Signing closed", terms)
            self.assertNotIn("I hereby sign it", terms)

        # Verify VRoid Studio & 52blendshapes provenance in ASSETS_LICENSE.md and NOTICE
        for rel in ("assets/brand/avalon/ASSETS_LICENSE.md", "NOTICE"):
            self.assertIn("hinzka/52blendshapes-for-VRoid-face", texts[rel])
            self.assertIn("VRoid_V110_Female_v1.1.3.vrm", texts[rel])
            self.assertIn("VRoid Studio", texts[rel])

        # Verify BYOK, non-hosted disclaimer, local telemetry & third-party trademark notices
        for rel in ("LEGAL_AND_COMPLIANCE.md", "README.md"):
            t = texts[rel]
            for token in (
                "BYOK",
                "ToS",
                "local_scan_enabled",
                "AVALON_BRAND_ASSETS=minimal",
                "AGPL-3.0",
                "OpenAI",
                "Anthropic",
                "Google",
                "Cursor",
            ):
                self.assertIn(token, t, f"Expected {token!r} in {rel}")

        for vendor in ("OpenAI", "Anthropic", "Google", "GitHub", "Cursor"):
            self.assertIn(vendor, texts["TRADEMARK_POLICY.md"])
            self.assertIn(vendor, texts["NOTICE"])


class AdapterAndTemplateComplianceTests(unittest.TestCase):
    def test_openai_compat_first_class_and_magpie_silent_compat_alias(self) -> None:
        self.assertIn("openai_compat", worker.ADAPTERS)
        self.assertIn("magpie", worker.ADAPTERS)
        self.assertNotIn("yetone/Magpie", worker.ADAPTERS["magpie"])

        # Default local endpoint for openai_compat_reply
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("desk.discussion.request.build_opener") as opener,
        ):
            call = opener.return_value.open
            call.return_value.__enter__.return_value.read.return_value = json.dumps(
                {"choices": [{"message": {"content": "标准网关回复"}, "finish_reason": "stop"}]}
            ).encode()
            reply = discussion.openai_compat_reply("default-chat", "测试问题")
            self.assertEqual(reply, "标准网关回复")
            req = call.call_args.args[0]
            self.assertEqual(req.full_url, "http://127.0.0.1:8771/v1/chat/completions")
            self.assertEqual(json.loads(req.data)["model"], "default-chat")
            self.assertNotIn("tools", json.loads(req.data))

        # Environment-driven URL and key for openai_compat_reply
        env_custom = {
            "AVALON_OPENAI_COMPAT_URL": "https://api.example.invalid/v1",
            "AVALON_OPENAI_COMPAT_KEY": "fixture-compat-key-only",
        }
        with (
            patch.dict(os.environ, env_custom, clear=True),
            patch("desk.discussion.request.build_opener") as opener,
        ):
            call = opener.return_value.open
            call.return_value.__enter__.return_value.read.return_value = json.dumps(
                {"choices": [{"message": {"content": "云端标准回复"}, "finish_reason": "stop"}]}
            ).encode()
            reply = discussion.openai_compat_reply("gpt-compat", "测试")
            self.assertEqual(reply, "云端标准回复")
            req = call.call_args.args[0]
            self.assertEqual(req.full_url, "https://api.example.invalid/v1/chat/completions")
            self.assertEqual(req.get_header("Authorization"), "Bearer fixture-compat-key-only")

        # Remote HTTPS without key is rejected
        with patch.dict(os.environ, {"AVALON_OPENAI_COMPAT_URL": "https://api.example.invalid/v1"}, clear=True):
            with self.assertRaises(CodexReadError):
                discussion.openai_compat_reply("gpt-compat", "测试")

        # Legacy magpie_reply stays backward-compatible
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("desk.discussion.request.build_opener") as opener,
        ):
            call = opener.return_value.open
            call.return_value.__enter__.return_value.read.return_value = json.dumps(
                {"choices": [{"message": {"content": "兼容别名回复"}, "finish_reason": "stop"}]}
            ).encode()
            self.assertEqual(discussion.magpie_reply("legacy/model", "测试"), "兼容别名回复")
            req = call.call_args.args[0]
            self.assertEqual(req.full_url, "http://127.0.0.1:3425/v1/chat/completions")

        # Catalog & discuss/execute_bounded_task work with openai_compat fields
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "sample"
            proj_dir.mkdir()
            (proj_dir / "relay-fixture.json").write_text(
                json.dumps({"name": "sample-proj", "version": "1.2.3"}), encoding="utf-8"
            )
            cat_path = root / "catalog.json"
            cat_path.write_text(
                json.dumps(
                    {
                        "projects": [
                            {
                                "scope": "demo",
                                "alias": "sample-proj",
                                "path": str(proj_dir),
                                "discussion_files": ["relay-fixture.json"],
                                "openai_compat_model": "default-chat",
                                "openai_compat_url": "http://127.0.0.1:11434/v1",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            cat = worker.Catalog(cat_path)
            proj = cat.projects[0]
            self.assertEqual(proj.openai_compat_model, "default-chat")
            self.assertEqual(proj.openai_compat_url, "http://127.0.0.1:11434/v1")

            with patch("desk.discussion.openai_compat_reply", return_value="1.2.3") as mock_reply:
                task = {
                    "action": "inspect",
                    "goal": "分析版本",
                    "context": "",
                    "acceptance": "返回版本",
                    "target": "agent-a",
                    "version": "readonly-v2",
                }
                res = discussion.execute_bounded_task("openai_compat", task, proj)
                self.assertEqual(res["status"], "succeeded")
                mock_reply.assert_called_once()
                self.assertEqual(mock_reply.call_args.kwargs["base_url"], "http://127.0.0.1:11434/v1")

    def test_pool_template_uses_neutral_aliases_and_passes_gateway_validation(self) -> None:
        tpl = pool_template()
        models = tpl["models"]
        self.assertIn("default-chat", models)
        self.assertIn("claude-official", models)
        self.assertIn("smart-pool", models)
        self.assertEqual(models["claude-official"]["protocols"], ["messages"])

        rewrite_plugin = next(p for p in tpl["plugins"] if p["type"] == "model_rewrite")
        matches = [r["match"] for r in rewrite_plugin["rules"]]
        for bad in ("claude-sonnet-*", "gpt-5*"):
            self.assertNotIn(bad, matches)

        env = {
            "RELAYDESK_MODEL_KEY": "template-gateway-key-0123456789",
            "PRIMARY_UPSTREAM_MODEL": "default-model-a",
            "PRIMARY_UPSTREAM_BASE": "https://primary.example/v1",
            "PRIMARY_UPSTREAM_KEY": "primary-key-fixture",
            "FALLBACK_UPSTREAM_MODEL": "claude-native-model",
            "FALLBACK_UPSTREAM_BASE": "https://fallback.example/v1",
            "FALLBACK_UPSTREAM_KEY": "fallback-key-fixture",
        }
        gw = Gateway(tpl, env)
        self.assertIn("default-chat", gw.pools)
        self.assertIn("claude-official", gw.pools)
        self.assertIn("smart-pool", gw.pools)


class ExperimentalBridgeDefaultOffTests(unittest.TestCase):
    def test_magpie_binding_and_pages_bridge_disabled_by_default(self) -> None:
        self.assertIn("默认关闭的可选实验连接器", magpie_binding.__doc__ or "")
        self.assertIn("默认关闭的可选实验连接器", pages_bridge.__doc__ or "")

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AVALON_ENABLE_EXPERIMENTAL_BRIDGES", "MAGPIE_CHAT_SESSION_DIR")
        }
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertFalse(magpie_binding.is_experimental_bridge_enabled())
            self.assertFalse(pages_bridge.is_experimental_bridge_enabled())
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(magpie_binding.BindingUnavailable):
                    magpie_binding.candidate_for(Path(tmp))
            with self.assertRaises(pages_bridge.ExperimentalBridgeDisabledError):
                with pages_bridge.AppServer():
                    pass
            self.assertEqual(pages_bridge.main(["probe"], enforce_experimental_flag=True), 2)

        # CLI invocation via python -m desk.pages_bridge must fail closed by default
        proc = subprocess.run(
            [sys.executable, "-m", "desk.pages_bridge", "probe"],
            cwd=REPO_ROOT,
            env=clean_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("AVALON_ENABLE_EXPERIMENTAL_BRIDGES=1", proc.stderr)

        # Explicit opt-in enables the switch cleanly
        with patch.dict(os.environ, {**clean_env, "AVALON_ENABLE_EXPERIMENTAL_BRIDGES": "1"}, clear=True):
            self.assertTrue(magpie_binding.is_experimental_bridge_enabled())
            self.assertTrue(pages_bridge.is_experimental_bridge_enabled())
            magpie_binding.require_experimental_bridge()
            pages_bridge.require_experimental_bridge()


class AllowancesLocalScanSwitchTests(unittest.TestCase):
    def test_local_scan_enabled_false_skips_local_probes_and_log_readers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / ".relay"
            state.mkdir()
            fake_home = root / "fake-home"
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".claude").mkdir(parents=True)

            engine = AllowancesEngine(
                state,
                home=fake_home,
                which=lambda name: f"/usr/bin/{name}" if name == "codex" else None,
                environ={"OPENAI_API_KEY": "fixture-presence-only"},
                clock=lambda: 1_765_000_000.0,
            )
            # Default enabled
            self.assertTrue(engine.is_local_scan_enabled())
            snap_on = engine.snapshot()
            self.assertTrue(snap_on["local_scan_enabled"])
            subs_on = {s["id"]: s for s in snap_on["subscriptions"]}
            self.assertTrue(subs_on["codex"]["detected"])
            self.assertTrue(subs_on["claude"]["detected"])

            # Disable local scan and persist to .relay/allowances.json
            upd = engine.update_settings({"local_scan_enabled": False})
            self.assertTrue(upd["ok"])
            self.assertFalse(upd["local_scan_enabled"])
            persisted = json.loads((state / "allowances.json").read_text(encoding="utf-8"))
            self.assertFalse(persisted["local_scan_enabled"])

            # Verify local presence & local telemetry collectors are completely skipped
            with (
                patch.object(engine, "_probe_local_presence", side_effect=AssertionError("local presence scanned")),
                patch.object(engine, "_collect_local_telemetry", side_effect=AssertionError("local telemetry scanned")),
            ):
                # Passive gateway headers continue to work even with local scan off
                engine.record_headers(
                    "anthropic",
                    {
                        "anthropic-ratelimit-unified-5h-utilization": "0.25",
                        "anthropic-ratelimit-unified-5h-reset": str(1_765_000_000 + 3600),
                    },
                    now=1_765_000_000.0,
                )
                snap_off = engine.snapshot(now=1_765_000_000.0)
            self.assertFalse(snap_off["local_scan_enabled"])
            subs_off = {s["id"]: s for s in snap_off["subscriptions"]}
            self.assertFalse(subs_off["codex"]["detected"])
            self.assertTrue(subs_off["claude"]["detected"])
            self.assertEqual(subs_off["claude"]["source"], "header")

            # Verify local_scan_enabled=False is preserved across subsequent record_headers & upsert_plan writes
            engine.upsert_plan({"id": "claude", "limit_5h": 500_000})
            persisted_after_plan = json.loads((state / "allowances.json").read_text(encoding="utf-8"))
            self.assertFalse(persisted_after_plan["local_scan_enabled"])

            # Verify HTTP handler /api/allowances/settings (GET/POST/PUT + SSE emission + validation)
            emitted_events = []

            class _FakeEventBus:
                def publish(self, event_type, payload, **kwargs):
                    emitted_events.append((event_type, payload, kwargs))

            fake_server = SimpleNamespace(
                state=state,
                worker_only=False,
                allowances=engine,
                store=SimpleNamespace(owner_id="owner", check_access=lambda actor: None),
                event_bus=_FakeEventBus(),
            )
            get_res = allowances.handle(fake_server, "owner", "GET", "/api/allowances/settings", None)
            self.assertTrue(get_res["ok"])
            self.assertFalse(get_res["local_scan_enabled"])
            self.assertIn("纯数值", get_res["transparency_note"])

            post_res = allowances.handle(
                fake_server, "owner", "POST", "/api/allowances/settings", {"local_scan_enabled": True}
            )
            self.assertTrue(post_res["ok"])
            self.assertTrue(post_res["local_scan_enabled"])

            put_res = allowances.handle(
                fake_server, "owner", "PUT", "/api/allowances/settings", {"local_scan_enabled": False}
            )
            self.assertTrue(put_res["ok"])
            self.assertFalse(put_res["local_scan_enabled"])
            self.assertEqual([ev[0] for ev in emitted_events], ["allowance.updated", "allowance.updated"])
            self.assertTrue(emitted_events[0][1]["local_scan_enabled"])
            self.assertFalse(emitted_events[1][1]["local_scan_enabled"])

            with self.assertRaises(Fault) as bad:
                allowances.handle(
                    fake_server, "owner", "POST", "/api/allowances/settings", {"local_scan_enabled": "yes"}
                )
            self.assertEqual(bad.exception.status, 400)


if __name__ == "__main__":
    unittest.main()
