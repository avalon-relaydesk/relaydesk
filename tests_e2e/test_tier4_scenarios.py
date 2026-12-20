"""Tier 4 — Real-World Application E2E Scenarios (5 tests)."""
from __future__ import annotations

import inspect
import json
import subprocess
import unittest
from unittest.mock import patch
import zipfile

from desk import windows_avalon_bundle

from tests_e2e.harness import EphemeralAvalonEnv, PYTHON_EXE, ROOT, make_synthetic_uuid


class TestTier4Scenarios(unittest.TestCase):
    def test_t4_scen_02_hub_windows_custom_persona_collaboration(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st_m, _ = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "win-builder",
                    "display_name": "Windows 构建官",
                    "role_title": "跨端工程师",
                    "persona_prompt": "Windows 端构建与打包",
                    "visual_preset": "traveler",
                    "execution_mode": "remote_spoke",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
                actor="owner",
            )
            self.assertEqual(st_m, 200)

            bundle_zip = env.root / "avalon-win-scen02.zip"
            sig = inspect.signature(windows_avalon_bundle.build_portable_bundle).parameters
            if "state_dir" in sig:
                extra_kwargs = {"state_dir": env.state}
            elif "state" in sig:
                extra_kwargs = {"state": env.state}
            else:
                self.fail("windows_avalon_bundle.build_portable_bundle must accept state_dir or state")
            res = windows_avalon_bundle.build_portable_bundle(
                bundle_zip,
                root=ROOT,
                default_form="custom-win-craft",
                **extra_kwargs,
            )
            self.assertTrue(res["ok"])
            with zipfile.ZipFile(bundle_zip, "r") as zf:
                personas_text = zf.read("avalon-personas.json").decode("utf-8")
                self.assertIn("win-builder", personas_text)

            spoke, _ = env.create_paired_spoke(
                node_id="win-builder-node",
                actor="win-builder-peer",
                form_id="custom-win-craft",
                display_name="Windows 构建官",
                role_title="跨端工程师",
                visual_preset="traveler",
            )
            self.assertEqual(spoke.form_id, "custom-win-craft")

            rc, report = env.run_cdp(mode="full", viewport="1440x900", scheme="dark", screenshots=False)
            self.assertEqual(rc, 0, report)

    def test_t4_scen_04_offline_oss_markdown_and_code_rendering(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            _, th = env.http_json(
                "/api/threads",
                method="POST",
                body={"key": make_synthetic_uuid(), "scope": "demo", "title": "离线 OSS 富文本展示"},
                actor="owner",
            )
            env.http_json(
                f"/api/threads/{th['id']}/messages",
                method="POST",
                body={
                    "key": make_synthetic_uuid(),
                    "text": (
                        "| 模块 | 状态 |\n| --- | --- |\n| Markdown | 通过 |\n\n"
                        "- [x] 离线渲染\n~~旧方案~~\n\n"
                        "```python\ndef avalon_ready() -> bool:\n    return True\n```"
                    ),
                },
                actor="owner",
            )

            for vp, scheme in (("1440x900", "dark"), ("390x844", "light")):
                rc, report = env.run_cdp(
                    mode="full",
                    viewport=vp,
                    scheme=scheme,
                    screenshots=True,
                    extra_args=["--check-markdown", "--require-rich-markdown"],
                )
                self.assertEqual(rc, 0, f"Offline OSS render failed for {vp}/{scheme}: {report}")

    def test_t4_scen_05_full_regression_ntfs3_and_repo_safety_audit(self):
        pub = subprocess.run([str(PYTHON_EXE), "-m", "probes.publication_check"], cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(pub.returncode, 0, pub.stdout + pub.stderr)

        for js_file in sorted((ROOT / "web").glob("*.js")):
            chk = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, f"node --check failed for {js_file}: {chk.stderr}")

        with EphemeralAvalonEnv() as env:
            with patch("desk.sqlite_compat.filesystem_type", return_value="ntfs3"):
                env.start_relay()
                import sqlite3
                with sqlite3.connect(str(env.state / "central.sqlite")) as conn:
                    self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")

        diff_proc = subprocess.run(["git", "-C", str(ROOT), "diff", "--name-only", "master..HEAD"], capture_output=True, text=True, check=True)
        for path in diff_proc.stdout.splitlines():
            self.assertFalse("备注-" in path)
            self.assertNotEqual(path.strip(), "docs/project-overview-cto.md")
            self.assertFalse(path.startswith(".relay/"))
