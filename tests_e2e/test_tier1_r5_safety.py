"""Tier 1 — R5: Repository Safety & Engineering Invariants (5 tests)."""
from __future__ import annotations

from contextlib import closing
import importlib
import os
from pathlib import Path
import sqlite3
import subprocess
import unittest
from unittest.mock import patch

from tests_e2e.harness import EphemeralAvalonEnv, PYTHON_EXE, ROOT, make_synthetic_uuid


class TestTier1R5Safety(unittest.TestCase):
    def test_t1_r5_01_ntfs3_delete_journal_across_new_tables(self):
        with EphemeralAvalonEnv() as env:
            db_path = env.state / "central.sqlite"
            with patch("desk.sqlite_compat.filesystem_type", return_value="ntfs3"):
                member_reg = importlib.import_module("desk.member_registry")
                self.assertTrue(hasattr(member_reg, "setup") or hasattr(member_reg, "MemberRegistry"))
                env.start_relay()
                with closing(sqlite3.connect(str(db_path))) as conn:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                    self.assertEqual(mode, "delete")
                    tables = {
                        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                    self.assertIn("avalon_members", tables)

    def test_t1_r5_02_publication_check_clean_on_full_repo(self):
        proc = subprocess.run(
            [str(PYTHON_EXE), "-m", "probes.publication_check"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"publication_check failed:\n{proc.stdout}\n{proc.stderr}")

    def test_t1_r5_03_tmpdir_dev_shm_ephemeral_isolation(self):
        tmpdir_env = os.environ.get("TMPDIR", "")
        if tmpdir_env:
            self.assertTrue(Path(tmpdir_env).is_dir())
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st, _ = env.http_json("/api/me", actor="owner")
            self.assertEqual(st, 200)
            self.assertFalse(env.state.resolve().is_relative_to(ROOT.resolve()))

    def test_t1_r5_04_clean_payloads_accepted_on_new_write_surfaces(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st_m, m_res = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "safe-reviewer",
                    "display_name": "安全审计员",
                    "role_title": "Reviewer",
                    "persona_prompt": "严格核查契约与安全边界",
                    "visual_preset": "knight",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
                actor="owner",
            )
            self.assertEqual(st_m, 200, m_res)

    def test_t1_r5_05_protected_branches_docs_and_configs_untouched(self):
        for args in (
            ["diff", "--name-only", "master..HEAD"],
            ["diff", "--name-only"],
            ["diff", "--cached", "--name-only"],
        ):
            diff_proc = subprocess.run(
                ["git", "-C", str(ROOT), *args],
                capture_output=True,
                text=True,
                check=True,
            )
            for line in diff_proc.stdout.splitlines():
                path = line.strip()
                if not path:
                    continue
                self.assertFalse("备注-" in path, f"Protected memo changed ({args}): {path}")
                self.assertNotEqual(path, "docs/project-overview-cto.md", f"Protected overview changed ({args})")
                self.assertFalse(path.startswith(".relay/"), f"Live .relay tracked/changed ({args}): {path}")
