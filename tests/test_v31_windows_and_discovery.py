"""Verification suite for Avalon v3.1 Track 1, Track 2 & Track 4:
cross-platform fs_compat, resilient Windows Task Scheduler, Windows-safe agent adapters,
idempotent boot-time CLI auto-discovery, ops grant diagnostics, portable Windows bundle,
and Tauri v2 configuration parity.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import xml.etree.ElementTree as ET
import zipfile

from desk import (
    admin,
    agent_adapters,
    auto_discovery,
    discussion,
    fs_compat,
    ops,
    service,
    windows_avalon_bundle,
    windows_startup,
)
from desk.pair_registry import UNTIL_REVOKED
from desk.server import Relay

REPO_ROOT = Path(__file__).resolve().parents[1]
HOST_PATH = type(Path())


class FsCompatTests(unittest.TestCase):
    def test_ensure_private_dir_and_private_tempdir_windows_vs_posix(self):
        with tempfile.TemporaryDirectory(prefix="v31-fs-") as tmp:
            root = Path(tmp)
            # POSIX uses 0o700
            posix_dir = fs_compat.ensure_private_dir(root / "posix-priv")
            self.assertTrue(posix_dir.is_dir())
            if os.name == "posix":
                self.assertEqual(posix_dir.stat().st_mode & 0o777, 0o700)

            # Windows avoids 0o700 lockout (uses 0o777 to inherit parent user DACL)
            seen_modes = []
            real_mkdir = HOST_PATH.mkdir

            def record_mkdir(path_self, mode=0o777, parents=False, exist_ok=False):
                seen_modes.append((path_self.name, mode))
                return real_mkdir(path_self, mode=mode, parents=parents, exist_ok=exist_ok)

            with (
                patch.object(fs_compat.os, "name", "nt"),
                patch.object(fs_compat, "Path", HOST_PATH),
                patch.object(HOST_PATH, "mkdir", record_mkdir),
            ):
                win_dir = fs_compat.ensure_private_dir(root / "win-priv")
                self.assertTrue(win_dir.is_dir())
                with fs_compat.private_tempdir(win_dir, prefix=".stage-") as staged:
                    self.assertTrue(staged.is_dir())
                    (staged / "probe.txt").write_text("ok", encoding="utf-8")
                self.assertFalse(staged.exists())

            self.assertTrue(seen_modes)
            for name, mode in seen_modes:
                if name in {"win-priv"} or name.startswith(".stage-"):
                    self.assertEqual(mode, 0o777)

            # protect_acl=True invokes desk.windows_acl.private_directory on Windows
            with (
                patch.object(fs_compat.os, "name", "nt"),
                patch.object(fs_compat, "Path", HOST_PATH),
                patch("desk.windows_acl.private_directory") as mock_acl,
            ):
                fs_compat.ensure_private_dir(root / "win-acl-root", protect_acl=True)
                mock_acl.assert_called_once_with(root / "win-acl-root")

    def test_resolve_venv_python_and_terminate_process_tree(self):
        with tempfile.TemporaryDirectory(prefix="v31-venv-") as tmp:
            root = Path(tmp)
            win_py = root / ".saber-venv" / "Scripts" / "python.exe"
            win_pyw = root / ".saber-venv" / "Scripts" / "pythonw.exe"
            win_py.parent.mkdir(parents=True)
            win_py.write_bytes(b"")
            win_pyw.write_bytes(b"")

            with patch.object(fs_compat.os, "name", "nt"), patch.object(fs_compat, "Path", HOST_PATH):
                self.assertEqual(fs_compat.resolve_venv_python(root, ".saber-venv"), win_py)
                self.assertEqual(
                    fs_compat.resolve_venv_python(root, ".saber-venv", prefer_pythonw=True),
                    win_pyw,
                )

            # Mock Windows process tree termination uses taskkill /PID <pid> /T /F
            fake_proc = SimpleNamespace(pid=42424, poll=lambda: None, terminate=lambda: None, kill=lambda: None)
            with (
                patch.object(fs_compat.os, "name", "nt"),
                patch.object(fs_compat, "Path", HOST_PATH),
                patch.object(fs_compat.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as mock_run,
            ):
                fs_compat.terminate_process_tree(fake_proc, force=True)
                argv = mock_run.call_args.args[0]
                self.assertIn("/PID", argv)
                self.assertIn("42424", argv)
                self.assertIn("/T", argv)
                self.assertIn("/F", argv)

    def test_ensure_headless_stdio_recovers_none_streams_for_pythonw(self):
        with tempfile.TemporaryDirectory(prefix="v31-stdio-") as tmp:
            log_file = Path(tmp) / "service.log"
            orig_out, orig_err = sys.stdout, sys.stderr
            handle = None
            try:
                sys.stdout = None
                sys.stderr = None
                handle = fs_compat.ensure_headless_stdio(log_file)
                self.assertIsNotNone(handle)
                self.assertIsNotNone(sys.stdout)
                self.assertIsNotNone(sys.stderr)
                print("headless-ok", flush=True)
                self.assertFalse(sys.stderr.isatty())
            finally:
                sys.stdout = orig_out
                sys.stderr = orig_err
                if handle is not None:
                    handle.close()
            self.assertIn("headless-ok", log_file.read_text(encoding="utf-8"))


class WindowsSchedulerResilienceTests(unittest.TestCase):
    def test_scheduler_script_and_xml_enforce_15s_delay_restart_and_5m_watchdog(self):
        script = windows_startup.SCHEDULER
        self.assertIn("Delay='PT15S'", script)
        self.assertIn("RestartCount=999", script)
        self.assertIn("RestartInterval='PT1M'", script)
        self.assertIn("MultipleInstances=2", script)
        self.assertIn("Interval='PT5M'", script)
        self.assertIn("StopAtDurationEnd=$false", script)
        self.assertIn("RDS_AT_STARTUP", script)
        self.assertIn("$logonType=if ($atStartup) { 2 } else { 3 }", script)

        # LogonTrigger XML (default)
        xml_logon = windows_startup.render_windows_task_xml(
            "Avalon-Node-Test",
            r"C:\Avalon\.venv\Scripts\pythonw.exe",
            "-X utf8 -m desk.service run --auto-discover-agents",
            r"C:\Avalon",
            at_startup=False,
        )
        root_logon = ET.fromstring(xml_logon)
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(root_logon.findtext(".//t:LogonTrigger/t:Delay", namespaces=ns), "PT15S")
        self.assertEqual(root_logon.findtext(".//t:Principals/t:Principal/t:LogonType", namespaces=ns), "InteractiveToken")
        self.assertEqual(root_logon.findtext(".//t:TimeTrigger/t:Repetition/t:Interval", namespaces=ns), "PT5M")
        self.assertEqual(root_logon.findtext(".//t:RestartOnFailure/t:Count", namespaces=ns), "999")
        self.assertEqual(root_logon.findtext(".//t:RestartOnFailure/t:Interval", namespaces=ns), "PT1M")
        self.assertEqual(root_logon.findtext(".//t:MultipleInstancesPolicy", namespaces=ns), "IgnoreNew")

        # BootTrigger XML (-AtStartup) uses S4U logon type for unattended boot before desktop logon
        xml_boot = windows_startup.render_windows_task_xml(
            "Avalon-Node-Headless",
            r"C:\Avalon\.venv\Scripts\pythonw.exe",
            "-X utf8 -m desk.service run",
            r"C:\Avalon",
            at_startup=True,
        )
        root_boot = ET.fromstring(xml_boot)
        self.assertEqual(root_boot.findtext(".//t:BootTrigger/t:Delay", namespaces=ns), "PT15S")
        self.assertEqual(root_boot.findtext(".//t:Principals/t:Principal/t:LogonType", namespaces=ns), "S4U")
        self.assertIsNone(root_boot.find(".//t:LogonTrigger", namespaces=ns))


class WindowsAdaptersAndDiscussionTests(unittest.TestCase):
    def test_probe_env_preserves_windows_essentials_and_strips_secrets(self):
        profile = PureWindowsPath(tempfile.gettempdir()) / "Sample Profile"
        fake_env = {
            "PATH": r"C:\Windows\System32",
            "SystemRoot": r"C:\Windows",
            "COMSPEC": r"C:\Windows\System32\cmd.exe",
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "USERPROFILE": str(profile),
            "APPDATA": str(profile / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(profile / "AppData" / "Local"),
            "OPENAI_API_KEY": "fixture-placeholder-api-key-value",
            "RELAY_TOKEN": "fixture-placeholder-relay-token",
        }
        filtered = agent_adapters._build_probe_env(fake_env)
        for keep in ("PATH", "SystemRoot", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
            self.assertIn(keep, filtered)
        self.assertNotIn("OPENAI_API_KEY", filtered)
        self.assertNotIn("RELAY_TOKEN", filtered)

    def test_probe_version_wraps_cmd_shim_on_windows_and_resolves_appdata_config(self):
        with tempfile.TemporaryDirectory(prefix="v31-win-probe-") as tmp:
            home = Path(tmp) / "alice"
            appdata = home / "AppData" / "Roaming"
            cfg = appdata / "Claude" / "settings.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")

            shim = Path(tmp) / "codex.cmd"
            shim.write_text("@echo off\r\necho codex 1.2.3\r\n", encoding="utf-8")

            captured = {}

            def fake_run(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["kwargs"] = kwargs
                return subprocess.CompletedProcess(cmd, 0, stdout="codex-cli 1.2.3\n", stderr="")

            with (
                patch.object(agent_adapters.os, "name", "nt"),
                patch.object(agent_adapters, "Path", HOST_PATH),
                patch.dict(os.environ, {"COMSPEC": r"C:\Windows\System32\cmd.exe", "APPDATA": str(appdata)}),
                patch.object(agent_adapters.subprocess, "run", side_effect=fake_run),
            ):
                ver = agent_adapters._probe_version(shim, home=home, use_cache=False)
                resolved_cfg = agent_adapters._resolve_config_path(agent_adapters.AGENT_MAP["claude"], home=home)

            self.assertEqual(ver, "codex-cli 1.2.3")
            self.assertEqual(captured["cmd"][:4], [r"C:\Windows\System32\cmd.exe", "/d", "/c", "call"])
            self.assertEqual(captured["cmd"][4], str(shim))
            self.assertEqual(resolved_cfg, cfg)

    def test_claude_adapter_and_windows_antigravity_stdin_prompt(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='{"type":"result","is_error":false,"result":"Claude 方案结论已确认"}\n',
                stderr="",
            )

        with (
            patch("desk.discussion.shutil.which", return_value="/usr/local/bin/claude"),
            patch("desk.discussion.subprocess.run", side_effect=fake_run),
        ):
            reply = discussion.cli_reply("claude", "请输出只读规划")
        self.assertEqual(reply, "Claude 方案结论已确认")
        self.assertEqual(captured["kwargs"]["input"], "请输出只读规划")
        self.assertIn("--permission-mode", captured["cmd"])
        self.assertIn("plan", captured["cmd"])

        # On Windows, antigravity must pass prompt via stdin (`-p -`) instead of unsafe `-p=<prompt>`.
        shim = PureWindowsPath(tempfile.gettempdir()) / "Sample Profile" / "AppData" / "Roaming" / "npm" / "agy.cmd"
        win_seen = {}

        def fake_win_agy(cmd, **kwargs):
            win_seen["cmd"] = cmd
            win_seen["kwargs"] = kwargs
            return subprocess.CompletedProcess(
                cmd, 0, stdout='{"status":"SUCCESS","response":"Windows agy 回复"}\n', stderr=""
            )

        with (
            patch.object(discussion.os, "name", "nt"),
            patch.object(discussion, "Path", HOST_PATH),
            patch.object(fs_compat, "Path", HOST_PATH),
            patch("desk.discussion.shutil.which", return_value=str(shim)),
            patch.dict(os.environ, {"COMSPEC": r"C:\Windows\System32\cmd.exe"}),
            patch("desk.discussion.subprocess.run", side_effect=fake_win_agy),
        ):
            out = discussion.cli_reply("antigravity", "包含 & % ^ 特殊字符的提示词")
        self.assertEqual(out, "Windows agy 回复")
        self.assertFalse(any(str(a).startswith("-p=") for a in win_seen["cmd"]))
        self.assertEqual(win_seen["kwargs"]["input"], "包含 & % ^ 特殊字符的提示词")
        self.assertEqual(win_seen["cmd"][:4], [r"C:\Windows\System32\cmd.exe", "/d", "/c", "call"])


class AutoDiscoveryAndServiceTests(unittest.TestCase):
    def _make_fake_cli(self, directory: Path, name: str, version_text: str) -> Path:
        if os.name == "nt":
            path = directory / f"{name}.cmd"
            path.write_text(f"@echo off\r\necho {version_text}\r\n", encoding="utf-8")
            return path
        path = directory / name
        path.write_text(f"#!/bin/sh\necho '{version_text}'\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_boot_auto_discovery_is_idempotent_and_never_touches_external_configs(self):
        with tempfile.TemporaryDirectory(prefix="v31-discover-") as tmp:
            root = Path(tmp)
            state = root / ".relay"
            fake_home = root / "home"
            fake_bin = root / "bin"
            fake_home.mkdir()
            fake_bin.mkdir()

            # Pre-create user external configs and verify byte-for-byte immutability.
            codex_cfg = fake_home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_original = 'model = "user-private-model"\n'
            codex_cfg.write_text(codex_original, encoding="utf-8")

            claude_cfg = fake_home / ".claude" / "settings.json"
            claude_cfg.parent.mkdir(parents=True)
            claude_original = '{"userOwned": true}\n'
            claude_cfg.write_text(claude_original, encoding="utf-8")

            self._make_fake_cli(fake_bin, "codex", "codex-cli 1.0.0")
            self._make_fake_cli(fake_bin, "claude", "claude 1.5.0")
            self._make_fake_cli(fake_bin, "agy", "antigravity 2.0.0")
            self._make_fake_cli(fake_bin, "hermes", "hermes 0.9.0")

            # Initialize default state (already has manual backend & expert, NOT claude or antigravity).
            admin.init(state, seed_demo=True)
            first = auto_discovery.sync_discovered_agents(
                state,
                REPO_ROOT / "fixtures" / "catalog.json",
                repo_root=root,
                home=fake_home,
                path_env=str(fake_bin),
                use_cache=False,
            )
            self.assertTrue(first["ok"])
            self.assertFalse(first["external_configs_modified"])
            # backend & expert reused; claude & antigravity newly registered!
            self.assertIn("backend", first["existing"])
            self.assertIn("expert", first["existing"])
            self.assertIn("claude", first["registered"])
            self.assertIn("antigravity", first["registered"])
            self.assertTrue((state / "tokens" / "claude").is_file())
            claude_tok_first = (state / "tokens" / "claude").read_text(encoding="utf-8")

            # Running a second time must be 100% idempotent (zero new actors, zero token rotation).
            second = auto_discovery.sync_discovered_agents(
                state,
                REPO_ROOT / "fixtures" / "catalog.json",
                repo_root=root,
                home=fake_home,
                path_env=str(fake_bin),
                use_cache=False,
            )
            self.assertEqual(second["registered"], [])
            self.assertEqual(set(second["existing"]), {"backend", "expert", "claude", "antigravity"})
            self.assertEqual((state / "tokens" / "claude").read_text(encoding="utf-8"), claude_tok_first)

            # External agent configs MUST remain untouched!
            self.assertEqual(codex_cfg.read_text(encoding="utf-8"), codex_original)
            self.assertEqual(claude_cfg.read_text(encoding="utf-8"), claude_original)

            # Verify deterministic journal mapping (legacy + dynamic workers/<actor>.sqlite).
            self.assertEqual(auto_discovery.journal_path_for_actor(state, "backend"), state / "backend.sqlite")
            self.assertEqual(auto_discovery.journal_path_for_actor(state, "expert"), state / "expert-check.sqlite")
            self.assertEqual(
                auto_discovery.journal_path_for_actor(state, "claude"),
                state / "workers" / "claude.sqlite",
            )

    def test_service_components_enable_mcp_form_hub_link_and_dynamic_workers(self):
        with tempfile.TemporaryDirectory(prefix="v31-svc-") as tmp:
            root = Path(tmp)
            state = root / ".relay"
            admin.init(state, seed_demo=True)
            catalog = REPO_ROOT / "fixtures" / "catalog.json"
            hub_link = root / "hub-link.json"
            hub_link.write_text('{"hub_url":"https://100.64.0.10:8767"}\n', encoding="utf-8")

            args = SimpleNamespace(
                operation="run",
                state=state,
                catalog=catalog,
                port=8765,
                pair=False,
                worker=["backend=codex", "claude=claude"],
                worker_catalog=[],
                feishu_config=None,
                mcp_http_port=8775,
                saber=True,
                saber_port=8779,
                saber_python=Path(sys.executable),
                saber_form="traveler",
                node_id="demo-windows",
                node_name="Windows 星海旅人",
                auto_discover_agents=False,
                hub_link=hub_link,
            )
            progs = service.components(args)
            # Dynamic claude worker gets workers/claude.sqlite without hitting old 3-actor ceiling
            self.assertIn("claude", progs)
            self.assertIn(str(state / "workers" / "claude.sqlite"), progs["claude"])
            # Saber command receives BOTH --enable-mcp and --mcp-url + form/node flags
            saber_cmd = progs["saber"]
            self.assertIn("--enable-mcp", saber_cmd)
            self.assertIn("--mcp-url", saber_cmd)
            self.assertIn("http://127.0.0.1:8775/mcp", saber_cmd)
            self.assertIn("--form", saber_cmd)
            self.assertIn("traveler", saber_cmd)
            self.assertIn("--node-id", saber_cmd)
            self.assertIn("demo-windows", saber_cmd)
            # Hub-link spawns zero-inbound Spoke federation daemon
            self.assertIn("node-federation", progs)
            self.assertIn("desk.node_federation", progs["node-federation"])
            self.assertIn("run-spoke", progs["node-federation"])

    def test_http_agents_rescan_endpoint_owner_only(self):
        with tempfile.TemporaryDirectory(prefix="v31-rescan-http-") as tmp:
            root = Path(tmp)
            state = root / ".relay"
            admin.init(state, seed_demo=True)
            owner_tok = (state / "tokens" / "owner").read_text(encoding="utf-8").strip()
            backend_tok = (state / "tokens" / "backend").read_text(encoding="utf-8").strip()

            fake_bin = root / "bin"
            fake_bin.mkdir()
            self._make_fake_cli(fake_bin, "claude", "claude 1.9.0")

            with Relay(("127.0.0.1", 0), state) as relay:
                thread = threading.Thread(target=relay.serve_forever, daemon=True)
                thread.start()
                opener = build_opener(ProxyHandler({}))
                base = f"http://127.0.0.1:{relay.server_port}"
                try:
                    # Non-owner agent is rejected with 403
                    req_agent = Request(
                        f"{base}/api/agents/rescan",
                        data=b"{}",
                        headers={"Authorization": f"Bearer {backend_tok}", "Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(HTTPError) as ctx:
                        opener.open(req_agent, timeout=5)
                    self.assertEqual(ctx.exception.code, 403)

                    # Owner rescan succeeds and reloads identities live
                    with patch.dict(os.environ, {"PATH": str(fake_bin)}):
                        req_owner = Request(
                            f"{base}/api/agents/rescan",
                            data=b"{}",
                            headers={"Authorization": f"Bearer {owner_tok}", "Content-Type": "application/json"},
                            method="POST",
                        )
                        with opener.open(req_owner, timeout=10) as resp:
                            rescan = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(rescan["ok"])
                    self.assertIn("claude", rescan["registered"])
                    self.assertFalse(rescan["external_configs_modified"])

                    # Newly registered claude immediately appears in /api/me
                    req_me = Request(f"{base}/api/me", headers={"Authorization": f"Bearer {owner_tok}"})
                    with opener.open(req_me, timeout=5) as resp:
                        me_data = json.loads(resp.read().decode("utf-8"))
                    member_ids = {m["id"] for m in me_data["members"]}
                    self.assertIn("claude", member_ids)
                finally:
                    relay.shutdown()
                    thread.join(timeout=5)


class OpsAndPortableBundleTests(unittest.TestCase):
    def test_ops_check_grants_distinguishes_expired_7day_vs_until_revoked(self):
        with tempfile.TemporaryDirectory(prefix="v31-ops-") as tmp:
            state = Path(tmp)
            reg_path = state / "pairing" / "registry.sqlite"
            reg_path.parent.mkdir(parents=True)
            now = time.time()
            with closing(sqlite3.connect(reg_path)) as conn:
                conn.execute(
                    "CREATE TABLE grants (actor TEXT PRIMARY KEY, scope TEXT, revoked INTEGER, device_until REAL, follow_after INTEGER)"
                )
                # Expired 7-day grant that had follow_after set (like old dot grant) -> NOT long_term_trusted!
                conn.execute(
                    "INSERT INTO grants VALUES ('dot', 'demo', 0, ?, 1)",
                    (now - 3600,),
                )
                # Active long-term trusted device (device_until == UNTIL_REVOKED) -> long_term_trusted == True!
                conn.execute(
                    "INSERT INTO grants VALUES ('codex-peer', 'demo', 0, ?, 1)",
                    (UNTIL_REVOKED,),
                )
                # Revoked UNTIL_REVOKED grant -> NOT long_term_trusted!
                conn.execute(
                    "INSERT INTO grants VALUES ('old-peer', 'demo', 1, ?, 1)",
                    (UNTIL_REVOKED,),
                )
                conn.commit()
            grants = {g["actor"]: g for g in ops.check_grants(state)}
            self.assertFalse(grants["dot"]["long_term_trusted"])
            self.assertTrue(grants["dot"]["expired"])
            self.assertTrue(grants["codex-peer"]["long_term_trusted"])
            self.assertFalse(grants["codex-peer"]["expired"])
            self.assertFalse(grants["old-peer"]["long_term_trusted"])

    def test_windows_avalon_bundle_build_integrity_and_zero_secrets(self):
        with tempfile.TemporaryDirectory(prefix="v31-bundle-") as tmp:
            out_zip = Path(tmp) / "Avalon-Windows-Portable-v3.5.5.zip"
            meta = windows_avalon_bundle.build_portable_bundle(
                out_zip,
                root=REPO_ROOT,
                default_form="traveler",
            )
            self.assertTrue(meta["ok"])
            self.assertTrue(out_zip.is_file())
            self.assertGreater(meta["file_count"], 50)

            check = windows_avalon_bundle.verify_bundle_zip(out_zip)
            self.assertTrue(check["ok"], check["issues"])

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("Install-Avalon.ps1", names)
                self.assertIn("Avalon-Status.ps1", names)
                self.assertIn("Avalon-Repair.ps1", names)
                self.assertIn("Start-Avalon.cmd", names)
                self.assertIn("README-Windows.md", names)
                self.assertIn("avalon-personas.json", names)
                self.assertIn("desk/fs_compat.py", names)
                self.assertIn("desk/auto_discovery.py", names)
                self.assertIn("desk/node_federation.py", names)
                self.assertIn("desk/member_registry.py", names)
                self.assertIn("saber_agent/daemon.py", names)
                # Ensure forbidden dirs/secrets are strictly absent
                for name in names:
                    self.assertFalse(name.startswith((".relay/", ".venv/", ".saber-venv/", ".mcp-venv/", ".git/")), name)
                    self.assertNotIn("__pycache__", name)
                    self.assertNotIn("备注-", name)

                personas_cat = json.loads(zf.read("avalon-personas.json").decode("utf-8"))
                self.assertEqual(personas_cat["schema"], "avalon.personas.v1")
                self.assertEqual(len(personas_cat["presets"]), 5)

                ps1_raw = zf.read("Install-Avalon.ps1")
                self.assertTrue(ps1_raw.startswith(b"\xef\xbb\xbf"), "PowerShell 5.1 UTF-8 BOM missing")
                ps1_text = ps1_raw.decode("utf-8-sig")
                self.assertNotIn("ValidateSet", ps1_text)
                self.assertIn("$RoleTitle", ps1_text)
                self.assertIn("$PersonaPrompt", ps1_text)
                self.assertIn("$VisualPreset", ps1_text)
                self.assertIn("$PersonaJson", ps1_text)
                self.assertIn("Delay = 'PT15S'", ps1_text)
                self.assertIn("RestartCount = 999", ps1_text)
                self.assertIn("Interval = 'PT5M'", ps1_text)
                self.assertIn("--auto-discover-agents", ps1_text)
                self.assertIn("desk.admin ensure-saber", ps1_text)
                self.assertIn("SaberDaemonServer", ps1_text)
                self.assertIn("$SaberPy = $VenvPy", ps1_text)
                self.assertIn("$EnableSaber = -not $SkipSaberVenv", ps1_text)
                self.assertNotIn("import google.adk", ps1_text)
                self.assertNotIn("$OwnerToken", ps1_text)
                status_text = zf.read("Avalon-Status.ps1").decode("utf-8-sig")
                for endpoint in ("$SaberPort/health", "$Port/healthz", "$McpPort/healthz"):
                    self.assertIn(endpoint, status_text)
                for name in ("avalon-mcp-http", "avalon-relaydesk", "native-lite"):
                    self.assertIn(name, status_text)
                self.assertIn("if ($ShowToken)", status_text)
                self.assertIn("desk.node_federation", ps1_text)
                self.assertIn("pair-spoke", ps1_text)
                self.assertIn("${env:ProgramFiles(x86)}", ps1_text)
                self.assertIn("$LogonType = if ($AtStartup) { 2 } else { 3 }", ps1_text)
                # Ensure broken inline Python here-string / non-existent --code flag never regress
                self.assertNotIn("desk.pair_client join", ps1_text)
                self.assertNotIn("create_once(tok_path", ps1_text)
                self.assertNotIn("display_name = if (", ps1_text)

                repair_text = zf.read("Avalon-Repair.ps1").decode("utf-8-sig")
                self.assertNotIn("ValidateSet", repair_text)
                self.assertIn("-PersonaJson", repair_text)

            # Verify desk.admin.ensure_saber_identity is idempotent & never rotates token
            saber_state = Path(tmp) / "saber-state"
            r1 = admin.ensure_saber_identity(saber_state, form_id="traveler")
            self.assertTrue(r1["created"])
            tok1 = (saber_state / "tokens" / "saber").read_text(encoding="utf-8")
            r2 = admin.ensure_saber_identity(saber_state, form_id="traveler")
            self.assertFalse(r2["created"])
            self.assertEqual((saber_state / "tokens" / "saber").read_text(encoding="utf-8"), tok1)
            ids_data = json.loads((saber_state / "identities.json").read_text(encoding="utf-8"))
            self.assertTrue(ids_data["saber"]["coordinator"])

            # Verify tamper detection rejects secret/state injection
            dirty_zip = Path(tmp) / "dirty.zip"
            with zipfile.ZipFile(out_zip, "r") as src, zipfile.ZipFile(dirty_zip, "w") as dst:
                for item in src.infolist():
                    dst.writestr(item, src.read(item.filename))
                dst.writestr(".relay/identities.json", '{"owner":{}}')
            bad_check = windows_avalon_bundle.verify_bundle_zip(dirty_zip)
            self.assertFalse(bad_check["ok"])
            self.assertTrue(any(".relay/identities.json" in i for i in bad_check["issues"]))

    def test_tauri_v2_and_github_workflow_v31_fixes(self):
        tauri_dir = REPO_ROOT / "desktop" / "src-tauri"
        caps = json.loads((tauri_dir / "capabilities" / "default.json").read_text(encoding="utf-8"))
        self.assertEqual(set(caps["windows"]), {"main", "quick-panel", "dynamic-island", "saber-pet"})

        conf = json.loads((tauri_dir / "tauri.conf.json").read_text(encoding="utf-8"))
        pkg = json.loads((REPO_ROOT / "desktop" / "package.json").read_text(encoding="utf-8"))
        cargo = (tauri_dir / "Cargo.toml").read_text(encoding="utf-8")
        relay_rs = (tauri_dir / "src" / "relay.rs").read_text(encoding="utf-8")

        self.assertEqual(conf["version"], "3.5.5")
        self.assertEqual(pkg["version"], "3.5.5")
        self.assertIn('version = "3.5.5"', cargo)
        self.assertIn('APP_VERSION: &str = "3.5.5"', relay_rs)
        self.assertNotIn("python3", conf["build"]["beforeBuildCommand"])
        self.assertIn("desk.service", relay_rs)
        self.assertIn("--auto-discover-agents", relay_rs)
        self.assertNotIn('"--host"', relay_rs)

        # Verify run_icons.mjs is valid ESM (uses import, never CommonJS require)
        run_icons = (REPO_ROOT / "desktop" / "scripts" / "run_icons.mjs").read_text(encoding="utf-8")
        self.assertIn("import {", run_icons)
        self.assertNotIn("require(", run_icons)

        wf_path = REPO_ROOT / ".github" / "workflows" / "windows-release.yml"
        self.assertTrue(wf_path.is_file())
        wf_text = wf_path.read_text(encoding="utf-8")
        self.assertIn("windows-latest", wf_text)
        self.assertIn("nsis,msi", wf_text)
        self.assertIn("desk.windows_avalon_bundle", wf_text)


if __name__ == "__main__":
    unittest.main()
