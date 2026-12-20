"""Tier 2 — Boundary, Negative & Error-Handling Tests across R1-R5 (28 tests)."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import unittest
from unittest.mock import patch
import zipfile

from desk import node_federation, sqlite_compat, windows_avalon_bundle
from desk.store import Fault

from tests_e2e.harness import (
    EphemeralAvalonEnv,
    PYTHON_EXE,
    ROOT,
    make_synthetic_pem,
    make_synthetic_secret,
    make_synthetic_uuid,
)


class TestTier2Boundaries(unittest.TestCase):
    # --- R1 Boundaries & Negatives (6) ---
    def test_t2_r1_01_faint_and_muted_contrast_boundary(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            for scheme in ("dark", "light"):
                rc, report = env.run_cdp(
                    mode="baseline",
                    viewport="1440x900",
                    scheme=scheme,
                    screenshots=False,
                    extra_args=["--check-contrast"],
                )
                self.assertEqual(rc, 0, f"{scheme} contrast boundary failed: {report}")
                checked = {(c["fg"], c["bg"]): c["ratio"] for c in report.get("contrastChecks", [])}
                for fg in ("--fg", "--fg-2", "--ctl-fg", "--muted", "--faint"):
                    for bg in ("--bg", "--card", "--card-2"):
                        if (fg, bg) in checked:
                            self.assertGreaterEqual(checked[(fg, bg)], 4.5, f"{scheme} {fg}@{bg}={checked[(fg, bg)]}")

    def test_t2_r1_02_font_size_floor_and_cjk_measure(self):
        css = (ROOT / "web" / "style.css").read_text(encoding="utf-8")
        # Catch <12px font-size sprawl (allow <= 3 intentional micro-badges at most, prefer 0)
        small_px = []
        for match in re.finditer(r"font-size\s*:\s*([0-9]+(?:\.[0-9]+)?)px", css):
            if float(match.group(1)) < 12.0:
                small_px.append(match.group(0))
        self.assertLessEqual(len(small_px), 3, f"Excessive <12px font-size declarations: {small_px}")
        self.assertRegex(css, r"max-width\s*:\s*(?:6[0-9]|7[0-2])ch")

    def test_t2_r1_03_malformed_markdown_and_xss_neutralization(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            _, th = env.http_json(
                "/api/threads",
                method="POST",
                body={"key": make_synthetic_uuid(), "scope": "demo", "title": "XSS 安全测试"},
                actor="owner",
            )
            nested_quotes = "> " * 50 + "deep quote"
            payload = (
                "<script>alert(1)</script>\n\n"
                "<img src=x onerror=alert(2)>\n\n"
                "[click](javascript:alert(3))\n\n"
                "```python\nunclosed_fence()\n\n"
                + nested_quotes
            )
            st, _ = env.http_json(
                f"/api/threads/{th['id']}/messages",
                method="POST",
                body={"key": make_synthetic_uuid(), "text": payload},
                actor="owner",
            )
            self.assertEqual(st, 200)
            rc, report = env.run_cdp(
                mode="baseline",
                viewport="1440x900",
                scheme="dark",
                screenshots=False,
                extra_args=["--check-xss-clean"],
            )
            self.assertEqual(rc, 0, report)

    def test_t2_r1_04_appearance_curtain_and_scheme_persistence(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            rc, report = env.run_cdp(
                mode="baseline",
                viewport="1440x900",
                scheme="dark",
                screenshots=False,
                extra_args=["--check-curtain-persist"],
            )
            self.assertEqual(rc, 0, report)
            self.assertEqual(report.get("curtainPersist"), {"scheme": "light", "policy": "calm"})

    def test_t2_r1_06_narrow_and_min_desktop_zero_overflow(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            for vp in ("390x844", "960x640"):
                rc, report = env.run_cdp(mode="full", viewport=vp, scheme="dark", screenshots=False)
                self.assertEqual(rc, 0, f"Overflow/layout check failed at {vp}: {report}")
                self.assertEqual(report["overflows"], [])

    # --- R2 Boundaries & Negatives (6) ---
    def test_t2_r2_01_invalid_member_and_form_slugs_rejected(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            for bad_id in ("", "A_bad", "1num", "../evil", "a" * 49, "a b"):
                st, res = env.http_json(
                    "/api/members",
                    method="POST",
                    body={
                        "id": bad_id,
                        "display_name": "Bad",
                        "role_title": "Tester",
                        "persona_prompt": "test",
                        "visual_preset": "knight",
                        "execution_mode": "local_cli",
                        "adapter": "codex",
                        "scopes": ["demo"],
                    },
                    actor="owner",
                )
                self.assertEqual(st, 400, f"Expected 400 for id={bad_id!r}, got {st}: {res}")

    def test_t2_r2_02_duplicate_member_and_non_owner_rejected(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st_dup, _ = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "backend",
                    "display_name": "Duplicate",
                    "role_title": "Dup",
                    "persona_prompt": "dup",
                    "visual_preset": "knight",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
                actor="owner",
            )
            self.assertEqual(st_dup, 409)

            st_non_owner, _ = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "unauth-member",
                    "display_name": "NoAuth",
                    "role_title": "Agent",
                    "persona_prompt": "x",
                    "visual_preset": "scholar",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
                actor="backend",
            )
            self.assertEqual(st_non_owner, 403)

    def test_t2_r2_03_oversized_fields_and_invalid_visual_preset(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            cases = [
                {"display_name": "", "persona_prompt": "ok", "visual_preset": "knight"},
                {"display_name": "X" * 241, "persona_prompt": "ok", "visual_preset": "knight"},
                {"display_name": "Valid", "persona_prompt": "P" * 2001, "visual_preset": "knight"},
                {"display_name": "Valid", "persona_prompt": "ok", "visual_preset": "invalid-preset"},
            ]
            for idx, extra in enumerate(cases):
                body = {
                    "id": f"bad-field-{idx}",
                    "role_title": "Role",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                    **extra,
                }
                st, res = env.http_json("/api/members", method="POST", body=body, actor="owner")
                self.assertEqual(st, 400, f"Case {idx} expected 400, got {st}: {res}")

    def test_t2_r2_04_federated_node_cap_boundary_and_hijack(self):
        with EphemeralAvalonEnv() as env:
            with patch.dict(os.environ, {"AVALON_MAX_FEDERATED_NODES": "8"}):
                store = node_federation.NodeFederationStore(env.state / "central.sqlite", state_dir=env.state)
                # 1 implicit Hub + 7 spokes = 8 cap
                for idx in range(1, 8):
                    node = store.upsert_node(
                        node_id=f"cap-spoke-{idx}",
                        form_id=f"custom-cap-{idx}",
                        display_name=f"Cap {idx}",
                        paired_actor=f"peer-{idx}",
                    )
                    self.assertEqual(node.form_id, f"custom-cap-{idx}")

                # Hijack attempt by different paired_actor
                with self.assertRaises(Fault) as hijack:
                    store.upsert_node(
                        node_id="cap-spoke-1",
                        form_id="custom-cap-1",
                        display_name="Hijacked",
                        paired_actor="evil-peer",
                    )
                self.assertEqual(hijack.exception.status, 403)

                # 8th spoke (= 9th total node) must fail with 409
                with self.assertRaises(Fault) as overflow:
                    store.upsert_node(
                        node_id="cap-spoke-overflow",
                        form_id="custom-cap-8",
                        display_name="Overflow",
                        paired_actor="peer-overflow",
                    )
                self.assertEqual(overflow.exception.status, 409)

    def test_t2_r2_05_archived_member_auth_and_dispatch_rejected(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st_c, _ = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "arch-target",
                    "display_name": "将归档成员",
                    "role_title": "Tester",
                    "persona_prompt": "test",
                    "visual_preset": "poet",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
                actor="owner",
            )
            self.assertEqual(st_c, 200)
            st_a, _ = env.http_json("/api/members/arch-target/archive", method="POST", body={"archived": True}, actor="owner")
            self.assertEqual(st_a, 200)

            st_me, _ = env.http_json("/api/me", actor="arch-target")
            self.assertIn(st_me, (401, 403))

            _, th = env.http_json("/api/threads", method="POST", body={"key": make_synthetic_uuid(), "scope": "demo", "title": "t"}, actor="owner")
            st_task, _ = env.http_json(
                f"/api/threads/{th['id']}/tasks",
                method="POST",
                body={
                    "key": make_synthetic_uuid(),
                    "target": "arch-target",
                    "action": "inspect",
                    "version": "v1",
                    "goal": "g",
                    "hint": "h",
                    "acceptance": "a",
                },
                actor="owner",
            )
            self.assertIn(st_task, (400, 403))

    def test_t2_r2_06_windows_bundle_invalid_slug_and_secret_rejection(self):
        with EphemeralAvalonEnv() as env:
            bad_zip = env.root / "bad-form.zip"
            with self.assertRaises(ValueError):
                windows_avalon_bundle.build_portable_bundle(bad_zip, root=ROOT, default_form="Bad Form!")

            leaky_zip = env.root / "leaky.zip"
            with zipfile.ZipFile(leaky_zip, "w") as zf:
                for req_name in (
                    "Install-Avalon.ps1",
                    "Avalon-Status.ps1",
                    "Avalon-Repair.ps1",
                    "Start-Avalon.cmd",
                    "README-Windows.md",
                    "avalon-bundle.json",
                    "desk/service.py",
                    "desk/server.py",
                    "desk/fs_compat.py",
                    "desk/auto_discovery.py",
                    "desk/node_federation.py",
                    "desk/windows_startup.py",
                    "saber_agent/daemon.py",
                    "web/index.html",
                    "web/app.js",
                    "web/saber-stage.js",
                ):
                    zf.writestr(req_name, "clean\n")
                zf.writestr("avalon-personas.json", json.dumps({"leaked": make_synthetic_secret()}))
            check = windows_avalon_bundle.verify_bundle_zip(leaky_zip)
            self.assertFalse(check["ok"])
            self.assertTrue(check["issues"])

    # --- R4 Boundaries & Negatives (5) ---
    def test_t2_r4_01_zero_external_network_calls_in_cdp(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            rc, report = env.run_cdp(mode="full", viewport="1440x900", scheme="dark", screenshots=False)
            self.assertEqual(rc, 0, report)
            self.assertEqual(report.get("externalRequests"), [])

    def test_t2_r4_02_zero_csp_unsafe_patterns_in_vendor(self):
        vendor_dir = ROOT / "web" / "vendor"
        self.assertTrue(vendor_dir.is_dir(), f"Missing {vendor_dir}")
        unsafe_re = re.compile(r"\beval\s*\(|new\s+Function\s*\(|\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML\s*\(|\.style\.|\bstyle\s*=")
        files = [p for p in vendor_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".js", ".mjs", ".css", ".svg", ".html"}]
        self.assertTrue(files, "No files found in web/vendor/")
        hits = []
        for path in files:
            txt = path.read_text(encoding="utf-8")
            m = unsafe_re.search(txt)
            if m:
                hits.append(f"{path.name}: {m.group(0)}")
        self.assertEqual(hits, [], f"CSP-unsafe patterns inside web/vendor/: {hits}")

    def test_t2_r4_03_adversarial_markdown_resilience(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            _, th = env.http_json("/api/threads", method="POST", body={"key": make_synthetic_uuid(), "scope": "demo", "title": "极限 Markdown"}, actor="owner")
            wide_header = "| " + " | ".join(f"C{i}" for i in range(60)) + " |"
            wide_sep = "| " + " | ".join("---" for _ in range(60)) + " |"
            wide_row = "| " + " | ".join(str(i) for i in range(60)) + " |"
            long_line = "word " * 800
            deep_list = "\n".join(("  " * min(i, 15)) + f"- item {i}" for i in range(40))
            adv = f"{wide_header}\n{wide_sep}\n{wide_row}\n\n{long_line}\n\n{deep_list}"
            st, _ = env.http_json(
                f"/api/threads/{th['id']}/messages",
                method="POST",
                body={"key": make_synthetic_uuid(), "text": adv[:7500]},
                actor="owner",
            )
            self.assertEqual(st, 200)
            t0 = time.monotonic()
            rc, report = env.run_cdp(mode="baseline", viewport="1440x900", scheme="dark", screenshots=False, extra_args=["--check-markdown"])
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 0, report)
            self.assertLess(elapsed, 20.0)

    def test_t2_r4_05_publication_check_clean_on_vendored_oss(self):
        self.assertTrue((ROOT / "web" / "vendor").is_dir(), "web/vendor/ missing")
        proc = subprocess.run(
            [str(PYTHON_EXE), "-m", "probes.publication_check"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"publication_check failed on vendored OSS:\n{proc.stdout}\n{proc.stderr}")

    # --- R5 Boundaries & Negatives (5) ---
    def test_t2_r5_01_wal_ioerr_runtime_fallback_to_delete(self):
        with EphemeralAvalonEnv() as env:
            db_path = env.root / "ioerr-fallback.db"
            raw_conn = sqlite3.connect(str(db_path))

            class _FailingWalConn:
                def __init__(self, inner):
                    self._inner = inner

                def execute(self, sql, *args, **kwargs):
                    if "PRAGMA journal_mode=WAL" in sql:
                        raise sqlite3.OperationalError("disk I/O error")
                    return self._inner.execute(sql, *args, **kwargs)

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            try:
                with patch("desk.sqlite_compat.supports_wal_shm", return_value=True):
                    mode = sqlite_compat.configure_connection(_FailingWalConn(raw_conn), db_path, set_journal=True)
                self.assertEqual(mode, "delete")
                actual = raw_conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                self.assertEqual(actual, "delete")
            finally:
                raw_conn.close()

    def test_t2_r5_02_private_material_rejected_on_new_endpoints(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            sensitive_samples = [
                "/home/" + "alice/.ssh/id_rsa",
                make_synthetic_secret(),
                make_synthetic_uuid(),
                make_synthetic_pem(),
            ]
            for idx, sample in enumerate(sensitive_samples):
                st_m, res_m = env.http_json(
                    "/api/members",
                    method="POST",
                    body={
                        "id": f"priv-mem-{idx}",
                        "display_name": "Test",
                        "role_title": "Role",
                        "persona_prompt": f"Prompt {sample}",
                        "visual_preset": "knight",
                        "execution_mode": "local_cli",
                        "adapter": "codex",
                        "scopes": ["demo"],
                    },
                    actor="owner",
                )
                self.assertEqual(st_m, 400, f"POST /api/members failed to reject sensitive sample {idx}: {res_m}")

    def test_t2_r5_03_max_body_content_type_and_origin_guards(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            oversized = b'{"x":"' + (b"a" * (65 * 1024)) + b'"}'
            st_413, _, _, _ = env.http_request("/api/members", method="POST", raw_body=oversized, headers={"Content-Type": "application/json"}, actor="owner")
            self.assertEqual(st_413, 413)

            st_415, _, _, _ = env.http_request("/api/members", method="POST", raw_body=b"{}", headers={"Content-Type": "text/plain"}, actor="owner")
            self.assertEqual(st_415, 415)

            st_403, _, _, _ = env.http_request(
                "/api/members",
                method="POST",
                body={"id": "bad-origin"},
                headers={"Origin": "https://evil.example"},
                actor="owner",
            )
            self.assertEqual(st_403, 403)

    def test_t2_r5_04_unauthenticated_and_worker_only_boundaries(self):
        with EphemeralAvalonEnv(worker_only=False) as env:
            env.start_relay()
            st_m, _ = env.http_json("/api/members", method="POST", body={}, actor=None)
            self.assertEqual(st_m, 401)
            st_rt, _ = env.http_json("/api/roundtables", actor=None)
            self.assertEqual(st_rt, 401)

        with EphemeralAvalonEnv(worker_only=True) as env_w:
            env_w.start_relay(worker_only=True)
            st_w_mem, _ = env_w.http_json("/api/members", method="POST", body={}, actor="owner")
            self.assertEqual(st_w_mem, 403)
            st_w_rt, _ = env_w.http_json("/api/roundtables", actor="owner")
            self.assertEqual(st_w_rt, 403)

    def test_t2_r5_05_path_traversal_and_non_allowlisted_static_blocked(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            for bad_path in (
                "/vendor/../.relay/identities.json",
                "/vendor/../../desk/server.py",
                "/../../etc/passwd",
                "/nonexistent-static.js",
            ):
                st, _, _, _ = env.http_request(bad_path, actor=None)
                self.assertEqual(st, 404, f"Expected 404 for {bad_path}, got {st}")
