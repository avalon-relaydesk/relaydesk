"""Tier 1 — R2: Custom Avalon Members, Raised Ceilings & Windows Bundle (6 tests)."""
from __future__ import annotations

from contextlib import closing
import inspect
import json
import sqlite3
import subprocess
import unittest
import zipfile

from desk import windows_avalon_bundle

from tests_e2e.harness import EphemeralAvalonEnv, PYTHON_EXE, ROOT, make_synthetic_uuid


class TestTier1R2Members(unittest.TestCase):
    def test_t1_r2_01_create_and_persist_custom_member(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            payload = {
                "id": "arch-lin",
                "display_name": "林架构师",
                "role_title": "系统架构师",
                "persona_prompt": "专注边界与接口设计",
                "capabilities": ["design", "review"],
                "visual_preset": "scholar",
                "accent_tone": "cobalt",
                "execution_mode": "local_cli",
                "adapter": "codex",
                "scopes": ["demo"],
                "coordinator": False,
            }
            st, created = env.http_json("/api/members", method="POST", body=payload, actor="owner")
            self.assertEqual(st, 200, f"POST /api/members failed: {created}")
            self.assertTrue(created.get("ok"))
            self.assertEqual(created["member"]["id"], "arch-lin")
            self.assertEqual(created["member"]["display_name"], "林架构师")

            # Verify SQLite persistence, identities.json sync, and token creation
            with closing(sqlite3.connect(env.state / "central.sqlite")) as conn:
                row = conn.execute(
                    "SELECT id, display_name, role_title, visual_preset FROM avalon_members WHERE id=?",
                    ("arch-lin",),
                ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(tuple(row), ("arch-lin", "林架构师", "系统架构师", "scholar"))
            ids = json.loads((env.state / "identities.json").read_text(encoding="utf-8"))
            self.assertIn("arch-lin", ids)
            self.assertTrue((env.state / "tokens" / "arch-lin").is_file())

            # Verify unified roster API and new member token auth
            st_list, roster = env.http_json("/api/members/personas", actor="owner")
            self.assertEqual(st_list, 200)
            self.assertGreaterEqual(len(roster.get("presets", [])), 5)
            self.assertTrue(any(m["id"] == "arch-lin" for m in roster.get("members", [])))

            st_me, me_data = env.http_json("/api/me", actor="arch-lin")
            self.assertEqual(st_me, 200)
            self.assertEqual(me_data["id"], "arch-lin")

    def test_t1_r2_02_edit_mutable_member_fields(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st, _ = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "arch-lin",
                    "display_name": "林架构师",
                    "role_title": "系统架构师",
                    "persona_prompt": "初始人设",
                    "visual_preset": "scholar",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
                actor="owner",
            )
            self.assertEqual(st, 200)

            st_patch, updated = env.http_json(
                "/api/members/arch-lin",
                method="PATCH",
                body={
                    "display_name": "首席架构师",
                    "role_title": "主架构师",
                    "visual_preset": "knight",
                    "scopes": ["demo", "ops"],
                },
                actor="owner",
            )
            self.assertEqual(st_patch, 200, f"PATCH /api/members/arch-lin failed: {updated}")
            self.assertTrue(updated.get("ok"))
            self.assertEqual(updated["member"]["display_name"], "首席架构师")
            self.assertEqual(updated["member"]["visual_preset"], "knight")

            st_list, roster = env.http_json("/api/members/personas", actor="owner")
            self.assertEqual(st_list, 200)
            found = next((m for m in roster["members"] if m["id"] == "arch-lin"), None)
            self.assertIsNotNone(found)
            self.assertEqual(found["role_title"], "主架构师")
            self.assertIn("ops", found["scopes"])

            st_me, me_data = env.http_json("/api/me", actor="arch-lin")
            self.assertEqual(st_me, 200)
            self.assertEqual(me_data["id"], "arch-lin")

    def test_t1_r2_03_archive_and_restore_preserving_history(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st, _ = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "arch-lin",
                    "display_name": "林架构师",
                    "role_title": "架构师",
                    "persona_prompt": "设计",
                    "visual_preset": "scholar",
                    "execution_mode": "local_cli",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
                actor="owner",
            )
            self.assertEqual(st, 200)

            st_t, th = env.http_json(
                "/api/threads",
                method="POST",
                body={"key": make_synthetic_uuid(), "scope": "demo", "title": "归档保留测试"},
                actor="owner",
            )
            self.assertEqual(st_t, 200)
            tid = th["id"]
            st_m, _ = env.http_json(
                f"/api/threads/{tid}/messages",
                method="POST",
                body={"key": make_synthetic_uuid(), "text": "归档前的历史建筑设计发言"},
                actor="arch-lin",
            )
            self.assertEqual(st_m, 200)

            st_arch, arch_res = env.http_json(
                "/api/members/arch-lin/archive",
                method="POST",
                body={"archived": True},
                actor="owner",
            )
            self.assertEqual(st_arch, 200, arch_res)
            st_me, owner_me = env.http_json("/api/me", actor="owner")
            self.assertEqual(st_me, 200)
            self.assertNotIn("arch-lin", {m["id"] for m in owner_me["members"]})

            # Historical message remains readable
            st_th, th_view = env.http_json(f"/api/threads/{tid}", actor="owner")
            self.assertEqual(st_th, 200)
            self.assertTrue(any(m["actor"] == "arch-lin" and "历史建筑设计发言" in m["text"] for m in th_view["messages"]))

            # Restore
            st_rest, rest_res = env.http_json(
                "/api/members/arch-lin/archive",
                method="POST",
                body={"archived": False},
                actor="owner",
            )
            self.assertEqual(st_rest, 200, rest_res)
            st_me2, owner_me2 = env.http_json("/api/me", actor="owner")
            self.assertIn("arch-lin", {m["id"] for m in owner_me2["members"]})
            st_mem, _ = env.http_json("/api/me", actor="arch-lin")
            self.assertEqual(st_mem, 200)

    def test_t1_r2_04_break_five_form_and_five_node_ceilings(self):
        with EphemeralAvalonEnv() as env:
            env.start_pair_federation()
            for idx in range(1, 13):
                form_id = f"custom-edge-{idx:02d}"
                _, info = env.create_paired_spoke(
                    node_id=f"spoke-{idx:02d}",
                    actor=f"peer-{idx:02d}",
                    form_id=form_id,
                    display_name=f"定制节点 {idx:02d}",
                    role_title=f"角色 {idx:02d}",
                    visual_preset="explorer",
                )
                self.assertTrue(info["sync"]["sync"]["ok"])

            st, nodes_resp = env.http_json("/api/nodes", actor="owner")
            self.assertEqual(st, 200)
            spokes = [n for n in nodes_resp.get("nodes", []) if str(n.get("node_id", "")).startswith("spoke-")]
            self.assertGreaterEqual(len(spokes), 12, f"Expected >= 12 federated nodes, got {len(spokes)}")
            forms = {n["form_id"] for n in spokes}
            self.assertIn("custom-edge-12", forms)

    def test_t1_r2_05_windows_bundle_custom_personas_and_slug_ps1(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st, _ = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "win-custom-arch",
                    "display_name": "Win 定制架构",
                    "role_title": "Windows 架构师",
                    "persona_prompt": "跨端 Windows 协同",
                    "visual_preset": "traveler",
                    "execution_mode": "remote_spoke",
                    "adapter": "codex",
                    "scopes": ["demo"],
                },
                actor="owner",
            )
            self.assertEqual(st, 200)

            out_zip = env.root / "avalon-windows-test.zip"
            sig = inspect.signature(windows_avalon_bundle.build_portable_bundle).parameters
            if "state_dir" in sig:
                extra_kwargs = {"state_dir": env.state}
            elif "state" in sig:
                extra_kwargs = {"state": env.state}
            else:
                self.fail("windows_avalon_bundle.build_portable_bundle must accept state_dir or state")
            res = windows_avalon_bundle.build_portable_bundle(
                out_zip,
                root=ROOT,
                default_form="custom-win-arch",
                **extra_kwargs,
            )
            self.assertTrue(res["ok"])
            verify_cli = subprocess.run(
                [str(PYTHON_EXE), "-m", "desk.windows_avalon_bundle", "verify", str(out_zip)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(verify_cli.returncode, 0, verify_cli.stderr)

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("avalon-personas.json", names)
                personas = json.loads(zf.read("avalon-personas.json").decode("utf-8"))
                serialized = json.dumps(personas, ensure_ascii=False)
                self.assertIn("win-custom-arch", serialized)
                self.assertNotIn(env.token("owner"), serialized)
                for ps1_name in ("Install-Avalon.ps1", "Avalon-Repair.ps1"):
                    ps1 = zf.read(ps1_name).decode("utf-8-sig")
                    self.assertNotIn("ValidateSet('knight','scholar','traveler','explorer','poet')", ps1)
                    self.assertNotIn('ValidateSet("knight"', ps1)
                install_ps1 = zf.read("Install-Avalon.ps1").decode("utf-8-sig")
                self.assertIn("PersonaJson", install_ps1)

    def test_t1_r2_06_saber_agent_custom_form_and_persona_profile(self):
        with EphemeralAvalonEnv() as env:
            env.start_relay()
            st, _ = env.http_json(
                "/api/members",
                method="POST",
                body={
                    "id": "custom-scholar-v2",
                    "display_name": "自定义智者 V2",
                    "role_title": "首席研究官",
                    "persona_prompt": "专注深度分析与系统验证",
                    "visual_preset": "scholar",
                    "execution_mode": "saber_sidecar",
                    "adapter": "saber",
                    "scopes": ["demo"],
                },
                actor="owner",
            )
            self.assertEqual(st, 200)

            from saber_agent.config import SaberConfig

            cfg = SaberConfig(state_dir=env.state, form_id="custom-scholar-v2")
            self.assertEqual(cfg.form_id, "custom-scholar-v2")
            profile = cfg.form_profile
            self.assertIsInstance(profile, dict)

            saber_py = ROOT / ".saber-venv" / "bin" / "python"
            if saber_py.is_file():
                probe = subprocess.run(
                    [str(saber_py), "-c", "import google.adk"],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                )
                if probe.returncode != 0:
                    saber_py = PYTHON_EXE
            else:
                saber_py = PYTHON_EXE

            proc = subprocess.run(
                [
                    str(saber_py),
                    "-m",
                    "saber_agent",
                    "--state",
                    str(env.state),
                    "--form",
                    "custom-scholar-v2",
                    "--print-card",
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            card = json.loads(proc.stdout)
            self.assertTrue(card.get("name"))
