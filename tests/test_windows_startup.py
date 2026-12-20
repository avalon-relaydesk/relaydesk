from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
import zipfile

from desk import windows_startup as startup
from desk.pair_client import private_directory


@unittest.skipUnless(os.name == "posix", "isolated relay fixture runs on Linux")
class StartupWorkerTLS(unittest.TestCase):
    def test_pinned_runtime_reconnects_twice_without_new_device_or_duplicate_delivery(self):
        from desk.pair import PairRelay, configure, issue
        from desk.pair_client import connect, private_directory
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, member, install, mailbox = (root / name for name in ("relay","成员","login","mailbox"))
            private_directory(member)
            install.mkdir(mode=0o700)
            with socket.socket() as pick:
                pick.bind(("127.0.0.1", 0))
                port = pick.getsockname()[1]
            configure(state, "127.0.0.1", "127.0.0.1/32", port)
            with PairRelay(state) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    actor = "test-startup-codex"
                    code = issue(state, actor, follow_owner=True)
                    version = startup.stage_runtime(install, f"https://127.0.0.1:{port}",
                                                    (state / "pairing/pickup/ca.pem").read_bytes())
                    _, grant = connect(version, member, lambda: code, actor)
                    original = json.loads((member / "device.json").read_text())["device"]
                    child_code = ("import sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
                                  "from desk.windows_startup import run_worker;run_worker(sys.argv[2],*map(Path,sys.argv[3:]))")
                    cmd = [sys.executable, "-I", "-u", "-c", child_code, str(version / "worker.pyz"), actor,
                           str(member), str(version), str(mailbox), str(install)]
                    for cycle in range(2):
                        with subprocess.Popen(cmd, cwd=install, env=dict(os.environ, XDG_STATE_HOME=str(root / "locks")),
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                            try:
                                # Wait for this run to authenticate. On its first run the mailbox
                                # adapter also closes the synthetic initialization task.
                                deadline = time.monotonic() + 8
                                while time.monotonic() < deadline:
                                    with sqlite3.connect(server.registry.path) as db:
                                        n = db.execute("select count(*) from audit where actor=? and operation='renewed'",
                                                       (actor,)).fetchone()[0]
                                    with sqlite3.connect(state / "central.sqlite") as db:
                                        count = db.execute("select count(*) from messages where task_id=? and kind='failed'",
                                                           (grant["task"],)).fetchone()[0]
                                    if n >= cycle+1 and count == 1:
                                        break
                                    if proc.poll() is not None:
                                        self.fail("pinned startup worker stopped unexpectedly")
                                    time.sleep(.05)
                                else:
                                    self.fail("pinned worker did not resume the original task")
                            finally:
                                proc.terminate()
                                proc.communicate(timeout=5)
                    self.assertEqual(json.loads((member / "device.json").read_text())["device"], original)
                finally:
                    server.shutdown()
                    thread.join(timeout=5)


class WindowsStartupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.actor = "codex-peer"
        self.home = self.root / "设备 two"
        private_directory(self.home)
        self.mailbox = self.root / "未使用的邮箱"
        self.package = self.root / "下载包 A&B"
        self.package.mkdir()
        self.endpoint = "https://127.0.0.1:8767"
        self.ca = b"public-test-ca"
        (self.package / "ca.pem").write_bytes(self.ca)
        (self.package / "endpoint.json").write_text(json.dumps({"url": self.endpoint}), encoding="utf-8")
        (self.home / "device.json").write_text(json.dumps({
            "actor": self.actor, "url": self.endpoint, "ca_hash": hashlib.sha256(self.ca).hexdigest(),
            "device": "test-detached-device-secret"
        }), encoding="utf-8")
        (self.home / "worker.token").write_text("test-detached-worker-token")

    def test_reuses_paired_device_and_pins_runnable_stable_copy_for_login(self):
        default = self.root / "profile" / "RelayDesk" / self.actor
        install = ["install", "--actor", self.actor, "--home", str(self.home),
                   "--package", str(self.package), "--mailbox", str(self.mailbox)]
        with patch.object(startup.sys, "platform", "win32"), patch.object(startup, "device_home", return_value=default), \
                patch.object(startup, "scheduler", return_value={"installed": True}) as scheduler:
            startup.main(install)
            first_args = scheduler.call_args.args
            startup.main(install)
            self.assertEqual(first_args, scheduler.call_args.args)
            _, actor, mark, folder, exe, args = first_args
            self.assertEqual((actor, str(uuid.UUID(mark))), (self.actor, mark))
            self.assertIn(subprocess.list2cmdline([str(self.home)]), args)
            self.assertIn(subprocess.list2cmdline([str(self.mailbox)]), args)
            bundle, = folder.glob("*/worker.pyz")
            self.assertNotIn(str(self.package), args)
            self.assertIn(str(bundle), args)
            self.assertEqual((bundle.parent / "ca.pem").read_bytes(), self.ca)
            self.assertEqual(json.loads((bundle.parent / "endpoint.json").read_text())["url"], self.endpoint)
            with zipfile.ZipFile(bundle) as archive:
                self.assertIn("desk/windows_startup.py", archive.namelist())
                self.assertFalse(any("device.json" in s or "worker.token" in s for s in archive.namelist()))
            result = subprocess.run([sys.executable, "-I", str(bundle), "--help"], cwd=folder,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            startup.main(["uninstall", "--actor", actor])
            self.assertEqual(scheduler.call_args.args[:3], ("uninstall", actor, mark))
        self.assertEqual((self.home / "worker.token").read_text(), "test-detached-worker-token")
        self.assertFalse(self.mailbox.exists())

    def test_endpoint_mismatch_cannot_install_or_rotate_device(self):
        default = self.root / "profile" / "RelayDesk" / self.actor
        (self.package / "ca.pem").write_bytes(b"different")
        with patch.object(startup.sys, "platform", "win32"), patch.object(startup, "device_home", return_value=default), \
                patch.object(startup, "scheduler") as scheduler:
            with self.assertRaisesRegex(ValueError, "已经配对"):
                startup.main(["install","--actor",self.actor,"--package",str(self.package),"--home",str(self.home)])
            scheduler.assert_not_called()
        self.assertEqual((self.home / "worker.token").read_text(), "test-detached-worker-token")

    def test_install_binds_checks_native_project_and_retries_schedule_without_rebinding(self):
        from desk import window_listener
        who, post = str(uuid.uuid4()), str(uuid.uuid4())
        default = self.root / "profile" / "RelayDesk" / self.actor
        cmd = ["install", "--actor", self.actor, "--home", str(self.home), "--package", str(self.package),
               "--mailbox", str(self.mailbox), "--bind-post", post]
        with patch.object(startup.sys, "platform", "win32"), patch.object(startup, "device_home", return_value=default), \
                patch.dict(os.environ, CODEX_THREAD_ID=who), patch.object(window_listener, "native_thread") as native, \
                patch.object(startup, "scheduler") as scheduler:
            native.return_value = {"id": who, "cwd": str(self.root)}
            with self.assertRaisesRegex(ValueError, "项目目录"):
                startup.main(cmd)
            scheduler.assert_not_called()
            self.assertFalse((self.home / "chat-window.sqlite").exists())
            native.return_value["cwd"] = str(Path.cwd())
            scheduler.side_effect = [ValueError("fixture scheduler unavailable"), {"installed": True}]
            with self.assertRaisesRegex(ValueError, "窗口提醒已绑定"):
                startup.main(cmd)
            result = startup.main(cmd)
            self.assertEqual(result["window"], {"enabled": True, "post": post, "action": "open-chat"})
            self.assertTrue(result["installed"])
            other = str(uuid.uuid4())
            with patch.dict(os.environ, CODEX_THREAD_ID=other):
                native.return_value["id"] = other
                with self.assertRaisesRegex(ValueError, "已有聊天绑定"):
                    startup.main(cmd)
            self.assertEqual(scheduler.call_count, 2)
            self.assertTrue((self.home / window_listener.MARKER).is_file())

    def test_contended_foreground_worker_is_left_alone_then_original_device_resumes(self):
        directory = self.root / "启动状态"
        directory.mkdir(mode=0o700)
        count = 0

        @contextmanager
        def occupied(home):
            nonlocal count
            self.assertEqual(home, self.home)
            count += 1
            if count == 1:
                raise OSError(errno.EACCES, "held by prior worker")
            yield

        def wait(_):
            self.assertEqual(json.loads((directory / "worker-status.json").read_text())["state"], "waiting-for-device-lock")
            serve.assert_not_called()

        with patch.object(startup, "device_lock", occupied), patch.object(startup, "serve_device") as serve, \
                patch.object(startup.time, "sleep", side_effect=wait):
            startup.run_worker(self.actor, self.home, self.package, self.mailbox, directory)
        opts, actual_home, code_provider = serve.call_args.args
        self.assertEqual((opts.watch,opts.adapter,opts.expect_agent,opts.mailbox,actual_home,code_provider),
                         (True,"mailbox",self.actor,self.mailbox,self.home,None))
        self.assertEqual(count, 2)

    def _fake_native_launch(self):
        exe = self.root / "fake-codex.exe"
        if not exe.exists():
            exe.write_bytes(b"fixture")
        return {"codex_command": [str(exe)], "codex_profile": str(self.root / "codex-profile")}

    def test_event_wake_installs_offline_and_client_reads_only_addressed_task(self):
        from desk import window_listener
        from datetime import datetime, timedelta, timezone
        import secrets
        default = self.root / "profile" / "RelayDesk" / self.actor
        session, post, task = [str(uuid.uuid4()) for _ in range(3)]
        cmd = ["install", "--actor", self.actor, "--home", str(self.home), "--package", str(self.package),
               "--mailbox", str(self.mailbox), "--bind-post", post, "--event-wake"]
        with patch.object(startup.sys, "platform", "win32"), patch.object(startup, "device_home", return_value=default), \
                patch.dict(os.environ, CODEX_THREAD_ID=session), patch.object(window_listener, "native_thread",
                return_value={"id":session,"cwd":str(Path.cwd())}), \
                patch.object(startup, "current_native_launch", return_value=self._fake_native_launch()), \
                patch.object(startup, "scheduler",
                return_value={"installed":True}), patch.object(socket, "create_connection",
                side_effect=AssertionError("offline install attempted a connection")):
            installed = startup.main(cmd)
            self.assertEqual(installed["window"]["action"], "event-wake")
            entry = default.parent.parent / "RelayDesk-startup" / self.actor / "client.json"
            client = json.loads(entry.read_text(encoding="utf-8"))
            self.assertTrue(Path(client["runtime"]).is_file())
            self.assertEqual(client["home"], str(self.home))
            data = {"v":1, "actor":self.actor, "thread":post, "task":task, "stage":"direct", "prompt":"示例问题",
                    "challenge":secrets.token_urlsafe(32),
                    "expires_at":(datetime.now(timezone.utc)+timedelta(minutes=1)).isoformat()}
            for tid in (task, str(uuid.uuid4())):
                (self.mailbox / "requests" / (tid+".json")).write_text(json.dumps(data | {"task":tid}), encoding="utf-8")
            items = startup.main(["next","--actor",self.actor,"--task",task])["requests"]
            self.assertEqual([item["task"] for item in items], [task])
            evidence = startup.main(["receipt", "--actor", self.actor, "--task", task])
            self.assertEqual((evidence["task"], evidence["thread"]), (task, post))
            with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid.uuid4())), self.assertRaises(ValueError):
                startup.main(["next","--actor",self.actor,"--task",task])

    def test_original_chat_can_bind_offline_before_desktop_user_installs(self):
        from desk import window_listener
        default = self.root / "profile" / "RelayDesk" / self.actor
        session, post = str(uuid.uuid4()), str(uuid.uuid4())
        paths = ["--actor", self.actor, "--home", str(self.home), "--package", str(self.package),
                 "--mailbox", str(self.mailbox)]
        with patch.object(startup.sys, "platform", "win32"), patch.object(startup, "device_home", return_value=default), \
                patch.object(window_listener, "native_thread", return_value={"id": session, "cwd": str(Path.cwd())}), \
                patch.object(startup, "current_native_launch", return_value=self._fake_native_launch()), \
                patch.object(startup, "scheduler", return_value={"installed": True}) as scheduler:
            with patch.dict(os.environ, CODEX_THREAD_ID=session):
                self.assertEqual(startup.main(["bind", *paths, "--bind-post", post, "--event-wake"])["action"], "event-wake")
            scheduler.assert_not_called()
            self.assertFalse((default.parent.parent / "RelayDesk-startup").exists())
            with patch.dict(os.environ, CODEX_THREAD_ID=""):
                self.assertTrue(startup.main(["install", *paths])["installed"])
            scheduler.assert_called_once()
            self.assertEqual(window_listener.control(self.home,self.actor,"status")["action"], "event-wake")

    def test_scheduler_passes_executable_arguments_as_data_and_refuses_name_collision(self):
        result = subprocess.CompletedProcess([], 21, stdout=b"", stderr=b"private diagnostic")
        with patch.dict(os.environ, SystemRoot=r"C:\Windows"), patch.object(startup.subprocess, "run",
                return_value=result) as run:
            with self.assertRaisesRegex(ValueError, "其他安装"):
                startup.scheduler("uninstall", self.actor, str(uuid.uuid4()), self.root, "C:/x & y/python.exe",
                                  '"用户 目录 & 数据"')
            command = run.call_args.args[0]
            self.assertFalse(any("用户 目录" in arg for arg in command))
            self.assertEqual(run.call_args.kwargs["env"]["RDS_ARGS"], '"用户 目录 & 数据"')
            self.assertNotIn("-ExecutionPolicy", command)

    def test_window_watch_uses_same_device_and_ends_with_scheduled_worker(self):
        entered, stopped = threading.Event(), threading.Event()

        def listen(actor, home, mailbox, stop):
            self.assertEqual((actor, home, mailbox), (self.actor, self.home, self.mailbox))
            entered.set()
            if stop.wait(5):
                stopped.set()

        def worker(*_):
            self.assertTrue(entered.wait(5))

        module = SimpleNamespace(watch_bound_window=listen, wake_listener=lambda path: None)
        with patch.dict(sys.modules, {"desk.window_listener": module}), patch.object(startup, "run_worker", worker):
            startup.run_with_listener(self.actor, self.home, self.package, self.mailbox, self.root)
        self.assertTrue(stopped.is_set())

    def test_stage_runtime_inherits_parent_acl_on_windows_and_cleans_up_on_error(self):
        folder = self.root / "stage-win"
        folder.mkdir(mode=0o700)
        seen_modes = []
        real_mkdir = Path.mkdir

        def record_mkdir(path_self, mode=0o777, parents=False, exist_ok=False):
            seen_modes.append((path_self.name, mode))
            return real_mkdir(path_self, mode=mode, parents=parents, exist_ok=exist_ok)

        with patch.object(startup.os, "name", "nt"), patch.object(Path, "mkdir", record_mkdir):
            version = startup.stage_runtime(folder, self.endpoint, self.ca)
        self.assertTrue((version / "worker.pyz").is_file())
        self.assertEqual(len(seen_modes), 1)
        self.assertTrue(seen_modes[0][0].startswith(".stage-"))
        self.assertEqual(seen_modes[0][1], 0o777)

        fail_folder = self.root / "stage-fail"
        fail_folder.mkdir(mode=0o700)
        with patch.object(Path, "write_bytes", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                startup.stage_runtime(fail_folder, self.endpoint, self.ca)
        self.assertEqual(list(fail_folder.iterdir()), [])

    def test_worker_owner_uses_inherited_acl_mode_on_windows(self):
        from desk import runtime
        host_path_cls = type(Path())
        seen = []
        real_mkdir = host_path_cls.mkdir

        def record_mkdir(path_self, mode=0o777, parents=False, exist_ok=False):
            if path_self.name == "worker-owners":
                seen.append(mode)
            return real_mkdir(path_self, mode=mode, parents=parents, exist_ok=exist_ok)

        with patch.object(runtime.os, "name", "nt"), \
                patch.object(runtime, "Path", host_path_cls), \
                patch.dict(os.environ, LOCALAPPDATA=str(self.root / "localapp")), \
                patch.object(host_path_cls, "mkdir", record_mkdir):
            with runtime.worker_owner("codex-peer", self.endpoint, "test-token"):
                pass
        self.assertEqual(set(seen), {0o777})

    def test_utf8_mode_and_text_file_reply_preserve_chinese_across_windows_startup(self):
        from desk import window_listener
        from datetime import datetime, timedelta, timezone
        import secrets
        default = self.root / "profile" / "RelayDesk" / self.actor
        session, post, task = [str(uuid.uuid4()) for _ in range(3)]
        cmd = ["install", "--actor", self.actor, "--home", str(self.home), "--package", str(self.package),
               "--mailbox", str(self.mailbox), "--bind-post", post, "--event-wake"]
        with patch.object(startup.sys, "platform", "win32"), patch.object(startup, "device_home", return_value=default), \
                patch.dict(os.environ, CODEX_THREAD_ID=session), \
                patch.object(window_listener, "native_thread", return_value={"id": session, "cwd": str(Path.cwd())}), \
                patch.object(startup, "current_native_launch", return_value=self._fake_native_launch()), \
                patch.object(startup, "scheduler", return_value={"installed": True}) as scheduler:
            startup.main(cmd)
            scheduled_args = scheduler.call_args.args[5]
            self.assertIn("-X utf8", scheduled_args)
            data = {"v": 1, "actor": self.actor, "thread": post, "task": task, "stage": "direct",
                    "prompt": "请回报 Avalon v1.0 的 Windows 中文接收状态。",
                    "challenge": secrets.token_urlsafe(32),
                    "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}
            (self.mailbox / "requests" / (task + ".json")).write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8")
            inbox = startup.main(["next", "--actor", self.actor, "--task", task])
            self.assertEqual(inbox["requests"][0]["prompt"], data["prompt"])
            answer = "已确认 Avalon v1.0 中文与标点正常，Windows 接收器未出现问号乱码。"
            reply_file = self.root / "win-reply.txt"
            reply_file.write_bytes(b"\xef\xbb\xbf" + answer.encode("utf-8"))
            submitted = startup.main(["reply", "--actor", self.actor, "--task", task,
                                      "--text-file", str(reply_file)])
            self.assertEqual(submitted, {"status": "submitted", "task": task})
            written = json.loads((self.mailbox / "replies" / (task + ".json")).read_text(encoding="utf-8"))
            self.assertEqual(written["text"], answer)
            retry = startup.main(["reply", "--actor", self.actor, "--task", task, "--text", answer])
            self.assertEqual(retry, {"status": "already-submitted", "task": task})
        # SCHEDULER configures UTF-8 and scheduler() accepts UTF-8 BOM JSON from PowerShell.
        self.assertIn("$OutputEncoding=", startup.SCHEDULER)
        self.assertIn("[Console]::OutputEncoding=", startup.SCHEDULER)
        bom_json = b"\xef\xbb\xbf" + json.dumps({"installed": True, "enabled": True, "state": 4}).encode("utf-8")
        completed = subprocess.CompletedProcess([], 0, stdout=bom_json, stderr=b"")
        with patch.dict(os.environ, SystemRoot=r"C:\Windows"), patch.object(startup.subprocess, "run",
                return_value=completed):
            info = startup.scheduler("status", self.actor, str(uuid.uuid4()), self.root)
        self.assertEqual(info["state"], "running")
        # pythonw.exe has sys.stdout/sys.stderr == None; _configure_utf8_stdio must not fail.
        with patch.object(startup.sys, "stdout", None), patch.object(startup.sys, "stderr", None):
            startup._configure_utf8_stdio()


@unittest.skipUnless(sys.platform == "win32" and os.environ.get("RELAY_TEST_WINDOWS_LOGON") == "1",
                     "requires Windows and opt-in for a disposable real user logon task")
class NativeSchedulerTests(unittest.TestCase):
    def test_create_inspect_reinstall_never_adopt_foreign_marker_and_remove(self):
        actor = "test-mailbox-" + uuid.uuid4().hex[:12]
        owner = str(uuid.uuid4())
        with tempfile.TemporaryDirectory(prefix="测试 RelayDesk ") as tmp:
            folder = Path(tmp)
            script = folder / "无外连测试.py"
            script.write_text("from pathlib import Path\nPath('started').write_text('ok')\n", encoding="utf-8")
            arguments = subprocess.list2cmdline(["-I", str(script)])
            try:
                installed = startup.scheduler("install", actor, owner, folder, sys.executable, arguments)
                self.assertTrue(installed["installed"])
                for _ in range(30):
                    if (folder / "started").is_file():
                        break
                    startup.time.sleep(.2)
                self.assertEqual((folder / "started").read_text(), "ok")
                with self.assertRaisesRegex(ValueError, "其他安装"):
                    startup.scheduler("uninstall", actor, str(uuid.uuid4()), folder)
                self.assertTrue(startup.scheduler("install", actor, owner, folder, sys.executable, arguments)["enabled"])
            finally:
                startup.scheduler("uninstall", actor, owner, folder)
            self.assertFalse(startup.scheduler("status", actor, owner, folder)["installed"])


if __name__ == "__main__":
    unittest.main()
