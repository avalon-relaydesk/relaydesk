"""Tier 0: E2E Harness, Chrome CDP probe, and Catalog Self-Tests (passes on baseline)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests_e2e.catalog import CATALOG
from tests_e2e.cli import validate_catalog
from tests_e2e.harness import EphemeralAvalonEnv, PYTHON_EXE, ROOT


class TestHarnessSelftest(unittest.TestCase):
    def test_t0_harness_01_tmpdir_isolation_and_state_init(self):
        tmp_base = os.environ.get("TMPDIR") or tempfile.gettempdir()
        self.assertTrue(Path(tmp_base).is_dir())
        with EphemeralAvalonEnv() as env:
            self.assertTrue(str(env.root).startswith(str(Path(tmp_base).resolve())))
            self.assertTrue((env.state / "identities.json").is_file())
            self.assertTrue((env.state / "tokens" / "owner").is_file())
            self.assertTrue((env.state / "tokens" / "saber").is_file())
            self.assertNotEqual(env.state.resolve(), (ROOT / ".relay").resolve())
        self.assertFalse(env.root.exists())

    def test_t0_harness_02_relay_auth_login_logout_and_sse_hello(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st_unauth, _ = env.http_json("/api/me", actor=None)
            self.assertEqual(st_unauth, 401)

            st_me, hdrs, _, me = env.http_request("/api/me", actor="owner")
            self.assertEqual(st_me, 200)
            self.assertEqual(me["id"], "owner")
            self.assertTrue(me["is_owner"])
            self.assertIn("default-src 'self'", hdrs.get("content-security-policy", ""))
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

            cookie = env.login_cookie("owner")
            st_cookie, cookie_me = env.http_json("/api/me", actor=None, cookie=cookie)
            self.assertEqual(st_cookie, 200)
            self.assertEqual(cookie_me["id"], "owner")

            st_out, _ = env.http_json("/api/logout", method="POST", body={}, actor=None, cookie=cookie)
            self.assertEqual(st_out, 200)
            st_after, _ = env.http_json("/api/me", actor=None, cookie=cookie)
            self.assertEqual(st_after, 401)

            st_sse, sse_hdrs, events = env.read_sse("/api/events/stream?once=1", actor="owner", max_events=1)
            self.assertEqual(st_sse, 200)
            self.assertIn("text/event-stream", sse_hdrs.get("content-type", ""))
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["event"], "hello")
            self.assertEqual(events[0]["data"]["actor"], "owner")

    def test_t0_harness_03_temp_git_repo_and_synthetic_codex_stub(self):
        with EphemeralAvalonEnv() as env:
            repo = env.create_temp_git_repo()
            git_res = subprocess.run(
                ["git", "-C", str(repo), "status", "--short"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(git_res.stdout.strip(), "")
            ut_res = subprocess.run(
                [str(PYTHON_EXE), "-m", "unittest", "test_sample.py"],
                cwd=str(repo),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(ut_res.returncode, 0)

            stub = env.make_synthetic_codex_stub(reply_text='{"version":"0.1.0"}')
            stub_res = subprocess.run([str(stub)], cwd=str(env.root), capture_output=True, text=True, check=True)
            self.assertIn("turn.completed", stub_res.stdout)
            self.assertIn("0.1.0", stub_res.stdout)

    def test_t0_harness_04_cdp_baseline_desktop_and_mobile(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            for viewport, scheme in (("1440x900", "dark"), ("390x844", "light")):
                rc, report = env.run_cdp(
                    mode="baseline",
                    viewport=viewport,
                    scheme=scheme,
                    screenshots=True,
                    extra_args=["--check-logout"] if viewport == "390x844" else [],
                )
                self.assertEqual(rc, 0, f"CDP baseline failed for {viewport}/{scheme}: {report}")
                self.assertTrue(report.get("ok"), report)
                self.assertEqual(report["runtimeExceptions"], [])
                self.assertEqual(report["consoleErrors"], [])
                self.assertEqual(report["cspViolations"], [])
                self.assertEqual(report["externalRequests"], [])
                self.assertEqual(report["overflows"], [])
                self.assertTrue(report["screenshots"], f"Missing screenshot for {viewport}/{scheme}")
                png_path = Path(report["screenshots"][0])
                self.assertTrue(png_path.is_file())
                self.assertTrue(png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_t0_harness_05_catalog_completeness_and_no_skips(self):
        errors, summary = validate_catalog()
        self.assertEqual(errors, [], f"Catalog validation failed: {errors}")
        self.assertEqual(summary["tier1_to_4_count"], 51)
        self.assertGreaterEqual(len(CATALOG), 57)
        for req in ("R1", "R2", "R4", "R5"):
            self.assertGreaterEqual(summary["by_requirement"][req]["tier_1"], 5)
            self.assertGreaterEqual(summary["by_requirement"][req]["tier_2"], 4)

    def test_t0_harness_06_protected_paths_untouched(self):
        pub = subprocess.run(
            [str(PYTHON_EXE), "-m", "probes.publication_check"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(pub.returncode, 0, f"publication_check failed:\n{pub.stdout}\n{pub.stderr}")
        for args in (
            ["diff", "--name-only", "master..HEAD"],
            ["diff", "--name-only"],
            ["diff", "--cached", "--name-only"],
        ):
            diff_res = subprocess.run(
                ["git", "-C", str(ROOT), *args],
                capture_output=True,
                text=True,
                check=True,
            )
            for path in diff_res.stdout.splitlines():
                p = path.strip()
                self.assertFalse(p.startswith(".relay/"), f"Live .relay changed ({args}): {p}")
                self.assertFalse("备注-" in p, f"Protected memo changed ({args}): {p}")
                self.assertNotEqual(p, "docs/project-overview-cto.md", f"Protected overview changed ({args}): {p}")
