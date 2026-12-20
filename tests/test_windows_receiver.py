import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import uuid

from desk import codex_reader, native_wake, window_listener, windows_receiver as receiver, windows_startup
from desk.pair_client import private_directory


class PortableReceiverTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.base = root / "local profile"
        self.package = root / "downloads" / "app"
        python = self.package.parent / "python"
        python.mkdir(parents=True)
        (python / "python.exe").write_bytes(b"interpreter fixture")
        (python / "python311._pth").write_bytes(b"python311.zip\n.\n../app\n")
        for name in ("desk/windows_receiver.py", "probes/windows_reconnect.py"):
            path = self.package / name
            path.parent.mkdir(parents=True)
            path.write_text("# Synthetic program", encoding="utf-8")
        (self.package / "ca.pem").write_bytes(b"CA fixture")
        self.url = "https://127.0.0.1:8767"
        (self.package / "endpoint.json").write_text(json.dumps({"url": self.url}), encoding="utf-8")
        self.actor, self.post = "desk-win", str(uuid.uuid4())
        (self.package / "receiver.json").write_text(json.dumps({"actor": self.actor, "post": self.post}))
        self.home = self.base / "RelayDesk" / "device2"
        self.home.parent.mkdir(parents=True, exist_ok=True)
        private_directory(self.home)
        self.key = "synthetic-device-key"
        (self.home / "device.json").write_text(json.dumps({"url": self.url,
            "actor": self.actor, "ca_hash": hashlib.sha256(b"CA fixture").hexdigest(), "device": self.key}))
        (self.home / "worker.token").write_text("synthetic-work-token")

    def install(self):
        return receiver.install(self.package, self.base, self.actor, self.post)

    def test_install_reuses_custom_device_and_stages_interpreter_for_scheduler_and_later_management(self):
        box = self.base / "mailbox with space"
        cfg = self.base / "RelayDesk-startup" / self.actor / "client.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"home": str(self.home), "mailbox": str(box)}))
        private = {file.name: file.read_bytes() for file in self.home.iterdir()}
        extra = self.package / "private-note.txt"
        extra.write_text("not program code")
        mock_run = MagicMock()
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = json.dumps({"installed": True, "enabled": True, "state": "running"})
        fake_subproc = SimpleNamespace(
            run=mock_run,
            PIPE=subprocess.PIPE,
            CREATE_NO_WINDOW=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid.uuid4())), \
                patch.object(receiver, "subprocess", fake_subproc):
            first = self.install()
            second = self.install()
        run = mock_run
        self.assertEqual(first, second)
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])
        argv = run.call_args.args[0]
        exe = Path(argv[0])
        version = exe.parent.parent
        self.assertTrue(exe.is_file())
        self.assertTrue(version.is_relative_to(self.base))
        self.assertFalse((version / "app/private-note.txt").exists())
        self.assertIn(str(self.home), argv)
        self.assertIn(str(box), argv)
        self.assertIn(self.post, argv)
        self.assertIn("--event-wake", argv)
        self.assertNotIn("cwd", run.call_args.kwargs)  # retain the original chat's project cwd
        self.assertEqual(private, {file.name: file.read_bytes() for file in self.home.iterdir()})
        shutil.rmtree(self.package.parent)
        self.assertEqual(exe.read_bytes(), b"interpreter fixture")
        self.assertIn(version.name, Path(first["launcher"]).read_text(encoding="ascii"))
        self.assertIn("$client.python", native_wake.receipt_prompt("mailbox", str(uuid.uuid4()),
                                                                self.post, self.actor, None))

    def test_unpaired_or_foreign_installed_device_is_left_untouched(self):
        cfg = self.base / "RelayDesk-startup" / self.actor / "client.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"home": str(self.base / "foreign"), "mailbox": str(self.base / "other box")}))
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid.uuid4())), patch.object(receiver, "stage") as stage:
            with self.assertRaisesRegex(ValueError, "现有登录任务"):
                self.install()
            cfg.unlink()
            (self.home / "worker.token").unlink()
            with self.assertRaisesRegex(ValueError, "未找到"):
                self.install()
            stage.assert_not_called()

    def test_missing_native_chat_fails_before_staging(self):
        with patch.dict(os.environ, CODEX_THREAD_ID=""), patch.object(receiver, "stage") as stage:
            with self.assertRaisesRegex(ValueError, "原 Windows Codex"):
                self.install()
            stage.assert_not_called()

    def test_scheduled_wake_pins_native_cli_and_npm_entry_after_login_path_changes(self):
        native = self.base / "custom Codex.exe"
        node = self.base / "node.exe"
        script = self.base / "node_modules/@openai/codex/bin/codex.js"
        script.parent.mkdir(parents=True)
        for file in (native, node, script):
            file.write_bytes(b"fixture")
        profile = str(self.base / "original Codex")
        # No native launch target exists beyond the synthetic binaries in this test.
        with patch.object(codex_reader, "_worker_command", None), \
             patch.object(codex_reader, "windows_msix_codex_dirs", return_value=[], create=True), \
             patch.object(codex_reader.shutil, "which", return_value=None), patch.dict(
                os.environ, PATH="", APPDATA="", LOCALAPPDATA="", USERPROFILE="",
                RELAY_CODEX_EXE=str(self.base / "other-app.exe")):
            for command in ([str(native)], [str(node), str(script)]):
                codex_reader.use_windows_launch(command, profile)
                self.assertEqual(codex_reader.codex_command(), command)
                self.assertEqual(os.environ["CODEX_HOME"], profile)
            with self.assertRaises(ValueError):
                codex_reader.use_windows_launch([str(node), str(self.base / "other-script.js")], profile)
            script.unlink()
            # Machine-wide Microsoft Store installs are independent of PATH.
            with patch.object(codex_reader, "_windows_codex_command",
                              side_effect=codex_reader.CodexReadError("no fixture installation")):
                with self.assertRaisesRegex(codex_reader.CodexReadError, "缺失"):
                    codex_reader.codex_command()
            if os.name == "nt":
                with patch.object(codex_reader, "_windows_codex_command", return_value=[str(native)]):
                    self.assertEqual(codex_reader.codex_command(), [str(native)])

    def test_native_callback_published_before_start_and_uninstall_disables_wakes_until_reinstall(self):
        session = str(uuid.uuid4())
        exe = self.base / "custom Codex.exe"
        exe.write_bytes(b"fixture")
        launch = {"codex_command": [str(exe)], "codex_profile": str(self.base / "custom profile")}
        mailbox = self.base / "custom inbox"
        cfg = self.base / "RelayDesk-startup" / self.actor / "client.json"
        args = ["install", "--actor", self.actor, "--package", str(self.package), "--home", str(self.home),
                "--mailbox", str(mailbox), "--bind-post", self.post, "--event-wake"]

        def start(mode, actor, marker, folder, *action):
            if mode == "install":
                callback = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(callback["codex_command"], [str(exe)])
                self.assertTrue(Path(callback["python"]).is_file())
                self.assertIn(str(exe), action[1])
                self.assertIn(launch["codex_profile"], action[1])
            return {"installed": mode != "uninstall", "enabled": True, "state": "running"}

        with patch.object(windows_startup.sys, "platform", "win32"), \
                patch.object(windows_startup, "device_home", return_value=self.base / "RelayDesk" / self.actor), \
                patch.dict(os.environ, CODEX_THREAD_ID=session), \
                patch.object(window_listener, "native_thread", return_value={"id": session, "cwd": str(Path.cwd())}), \
                patch.object(windows_startup, "current_native_launch", return_value=launch), \
                patch.object(windows_startup, "scheduler", side_effect=start) as scheduler:
            windows_startup.main(args)
            previous = json.loads(cfg.read_text(encoding="utf-8"))
            original_device = (self.home / "device.json").read_bytes()
            scheduler.side_effect = ValueError("unavailable scheduler")
            with self.assertRaisesRegex(ValueError, "未获确认"):
                windows_startup.main(args)
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8")), previous)
            scheduler.side_effect = start
            self.assertFalse(windows_startup.main(["uninstall", "--actor", self.actor])["window"]["enabled"])
            self.assertEqual((self.home / "device.json").read_bytes(), original_device)
            self.assertFalse((self.home / window_listener.MARKER).exists())
            self.assertTrue(windows_startup.main(args)["window"]["enabled"])
            self.assertTrue((self.home / window_listener.MARKER).exists())

    def test_stage_inherits_parent_acl_on_windows_and_cleans_up_on_error(self):
        folder = self.base / "staged-win"
        folder.mkdir(mode=0o700, parents=True)
        stage_modes = []
        real_mkdir = Path.mkdir

        def record_mkdir(path_self, mode=0o777, parents=False, exist_ok=False):
            if path_self.name.startswith(".stage-"):
                stage_modes.append(mode)
            return real_mkdir(path_self, mode=mode, parents=parents, exist_ok=exist_ok)

        with patch.object(receiver.os, "name", "nt"), patch.object(Path, "mkdir", record_mkdir):
            dest = receiver.stage(self.package.parent, folder)
        self.assertTrue((dest / "python/python.exe").is_file())
        self.assertEqual(stage_modes, [0o777])

        fail_folder = self.base / "staged-fail"
        fail_folder.mkdir(mode=0o700, parents=True)
        with patch.object(receiver.shutil, "copyfile", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                receiver.stage(self.package.parent, fail_folder)
        self.assertEqual(list(fail_folder.iterdir()), [])

    def test_utf8_hardening_in_launcher_wake_prompt_and_handoff_script(self):
        from desk import windows_package
        launcher_text = windows_package.LAUNCHER.decode("ascii")
        self.assertIn("PYTHONUTF8=1", launcher_text)
        self.assertIn("PYTHONIOENCODING=utf-8", launcher_text)
        self.assertIn("-X utf8", launcher_text)
        prompt = native_wake.receipt_prompt("mailbox", str(uuid.uuid4()), self.post, self.actor, None)
        self.assertIn("$OutputEncoding=$utf8", prompt)
        self.assertIn("[Console]::OutputEncoding=$utf8", prompt)
        self.assertIn("--text-file", prompt)
        self.assertIn("py -3 -X utf8", prompt)
        handoff_ps1 = (Path(__file__).resolve().parents[1] / "probes/windows_handoff.ps1").read_text(encoding="utf-8")
        self.assertIn("$OutputEncoding = $utf8NoBom", handoff_ps1)
        self.assertIn("[Console]::InputEncoding = $utf8NoBom", handoff_ps1)
        self.assertIn("[Console]::OutputEncoding = $utf8NoBom", handoff_ps1)
        self.assertIn("$env:PYTHONUTF8 = '1'", handoff_ps1)
        self.assertIn("& py -3 -X utf8", handoff_ps1)
