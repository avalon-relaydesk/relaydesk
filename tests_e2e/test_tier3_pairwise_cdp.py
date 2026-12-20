"""Tier 3 — Cross-Feature Pairwise Combinations & Headless Chrome CDP Matrix (9 tests)."""
from __future__ import annotations

import inspect
import json
import subprocess
import unittest
from unittest.mock import patch
import zipfile

from desk import windows_avalon_bundle

from tests_e2e.harness import EphemeralAvalonEnv, PYTHON_EXE, ROOT, make_synthetic_uuid


class TestTier3PairwiseAndCDP(unittest.TestCase):
    # --- Pairwise Cross-Feature Tests (3) ---
    def test_t3_pw_01_custom_member_windows_bundle_and_federation(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st_m, _ = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "win-qa",
                    "display_name": "QA 哨兵",
                    "role_title": "Windows QA",
                    "persona_prompt": "负责跨端打包与回归校验",
                    "visual_preset": "traveler",
                    "execution_mode": "remote_spoke",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
                actor="owner",
            )
            self.assertEqual(st_m, 200)

            zip_out = env.root / "win-qa-bundle.zip"
            sig = inspect.signature(windows_avalon_bundle.build_portable_bundle).parameters
            if "state_dir" in sig:
                extra_kwargs = {"state_dir": env.state}
            elif "state" in sig:
                extra_kwargs = {"state": env.state}
            else:
                self.fail("windows_avalon_bundle.build_portable_bundle must accept state_dir or state")
            bundle_res = windows_avalon_bundle.build_portable_bundle(
                zip_out,
                root=ROOT,
                default_form="custom-qa",
                **extra_kwargs,
            )
            self.assertTrue(bundle_res["ok"])
            with zipfile.ZipFile(zip_out, "r") as zf:
                personas_text = zf.read("avalon-personas.json").decode("utf-8")
                self.assertIn("win-qa", personas_text)

            spoke, _ = env.create_paired_spoke(
                node_id="win-qa-node",
                actor="win-qa-peer",
                form_id="custom-qa",
                display_name="QA 哨兵",
                role_title="Windows QA",
                visual_preset="traveler",
            )
            self.assertEqual(spoke.form_id, "custom-qa")

    def test_t3_pw_02_static_vendor_tauri_and_publication(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            vendor_dir = ROOT / "web" / "vendor"
            self.assertTrue(vendor_dir.is_dir())
            for item in sorted(vendor_dir.iterdir()):
                if item.is_file():
                    st, hdrs, _, _ = env.http_request(f"/vendor/{item.name}", actor=None)
                    self.assertEqual(st, 200, f"Failed serving /vendor/{item.name}")
                    self.assertIn("default-src 'self'", hdrs.get("content-security-policy", ""))

            tauri_conf = json.loads((ROOT / "desktop" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
            self.assertTrue(any("**" in k or k.endswith("web/") for k in tauri_conf.get("bundle", {}).get("resources", {}) if "web" in k))

            pub = subprocess.run([str(PYTHON_EXE), "-m", "probes.publication_check"], cwd=str(ROOT), capture_output=True, text=True)
            self.assertEqual(pub.returncode, 0, pub.stdout + pub.stderr)

    def test_t3_pw_04_seven_custom_members_in_sanctuary_stage_ui(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            for idx in range(1, 8):
                st, _ = env.http_json(
                    "/api/members",
                    method="POST",
                    body={
                        "id": f"custom-seat-{idx}",
                        "display_name": f"自定义成员 {idx}",
                        "role_title": f"角色 {idx}",
                        "persona_prompt": "协同",
                        "visual_preset": ("knight", "scholar", "traveler", "explorer", "poet")[idx % 5],
                        "execution_mode": "local_cli",
                        "adapter": "codex",
                        "scopes": ["demo"],
                    },
                    actor="owner",
                )
                self.assertEqual(st, 200)

            rc, report = env.run_cdp(
                mode="full",
                viewport="1440x900",
                scheme="dark",
                screenshots=False,
                extra_args=["--min-sanctuary-members=7"],
            )
            self.assertEqual(rc, 0, f"Sanctuary stage truncated >5 members: {report}")

    # --- Headless Chrome CDP Matrix (4 cells) ---
    def test_t3_cdp_01_desktop_1440x900_dark(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            rc, report = env.run_cdp(mode="full", viewport="1440x900", scheme="dark", screenshots=True)
            self.assertEqual(rc, 0, report)
            self.assertTrue(report["screenshots"])

    def test_t3_cdp_02_desktop_1440x900_light(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            rc, report = env.run_cdp(mode="full", viewport="1440x900", scheme="light", screenshots=True)
            self.assertEqual(rc, 0, report)
            self.assertTrue(report["screenshots"])

    def test_t3_cdp_03_mobile_390x844_dark(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            rc, report = env.run_cdp(mode="full", viewport="390x844", scheme="dark", screenshots=True)
            self.assertEqual(rc, 0, report)
            self.assertTrue(report["screenshots"])
            st, created = env.http_json(
                "/api/threads",
                method="POST",
                body={"key": make_synthetic_uuid(), "scope": "demo", "title": "移动端原帖输入区校验 Dark"},
                actor="owner",
            )
            self.assertEqual(st, 200, created)
            rc_active, report_active = env.run_cdp(
                mode="full",
                viewport="390x844",
                scheme="dark",
                screenshots=False,
                extra_args=["--check-active-composer"],
            )
            self.assertEqual(rc_active, 0, report_active)

    def test_t3_cdp_04_mobile_390x844_light(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            rc, report = env.run_cdp(mode="full", viewport="390x844", scheme="light", screenshots=True)
            self.assertEqual(rc, 0, report)
            self.assertTrue(report["screenshots"])
            st, created = env.http_json(
                "/api/threads",
                method="POST",
                body={"key": make_synthetic_uuid(), "scope": "demo", "title": "移动端原帖输入区校验 Light"},
                actor="owner",
            )
            self.assertEqual(st, 200, created)
            rc_active, report_active = env.run_cdp(
                mode="full",
                viewport="390x844",
                scheme="light",
                screenshots=False,
                extra_args=["--check-active-composer"],
            )
            self.assertEqual(rc_active, 0, report_active)
