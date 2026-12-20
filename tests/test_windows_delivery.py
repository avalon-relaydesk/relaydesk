"""Exercise the packaged Python application and owner UI API against an isolated TLS relay."""
import ast
from contextlib import ExitStack
from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

from desk import windows_package
from desk.pair import PairRelay, configure, issue
from desk.pair_client import connect, private_directory
from desk.server import Relay
from desk.worker import Client
from desk.worker_download import WINDOWS_PATH


class WindowsDeliveryTests(unittest.TestCase):
    def test_cloud_host_has_no_top_level_pair_or_server_imports(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "desk/cloud_host.py").read_text(encoding="utf-8"))
        top_imports = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                if node.module:
                    top_imports.add(node.module.split(".")[0])
                else:
                    top_imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.Import):
                top_imports.update(alias.name.split(".")[1] for alias in node.names if alias.name.startswith("desk."))
        self.assertFalse(top_imports & {"pair", "server"}, f"unexpected top-level imports: {sorted(top_imports)}")
        self.assertNotIn("pair", windows_package.MODULES)
        self.assertNotIn("server", windows_package.MODULES)

    @unittest.skipIf(os.name == "nt", "POSIX fcntl PairRelay enrollment fixture runs on Linux")
    def test_download_and_two_dispatches_across_worker_restart(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            state, home, mailbox = root / "relay", root / "device", root / "mailbox"
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            configure(state, "127.0.0.1", "127.0.0.1/32", port)
            ui = stack.enter_context(Relay(("127.0.0.1", 0), state))
            tls = stack.enter_context(PairRelay(state))
            for server in (ui, tls):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                stack.callback(thread.join)
                stack.callback(server.shutdown)

            actor = "windows-member"
            code = issue(state, actor, follow_owner=True)
            private_directory(home)
            pairing_files = root / "original-kit"
            pairing_files.mkdir()
            shutil.copyfile(state / "pairing/endpoint.json", pairing_files / "endpoint.json")
            shutil.copyfile(state / "pairing/pickup/ca.pem", pairing_files / "ca.pem")
            _, grant = connect(pairing_files, home, lambda: code, actor)
            post = grant["thread"]
            # CI runs the packaged application using host Python. The actual Windows
            # distribution is digest-checked independently when creating a release.
            runtime = root / "synthetic-runtime.zip"
            with zipfile.ZipFile(runtime, "w") as z:
                z.writestr("python.exe", b"synthetic test")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                windows_package.publish(state, actor, runtime, runtime)
            with patch.object(windows_package, "PYTHON_SHA256", sha256(runtime.read_bytes()).hexdigest()), \
                    patch.object(windows_package, "WEBSOCKETS_SHA256", sha256(runtime.read_bytes()).hexdigest()):
                release = windows_package.publish(state, actor, runtime, runtime)
            ca = state / "pairing/pickup/ca.pem"
            conn = http.client.HTTPSConnection("127.0.0.1", port, context=ssl.create_default_context(cafile=ca))
            stack.callback(conn.close)
            conn.request("GET", WINDOWS_PATH + release["sha256"] + ".zip")
            res = conn.getresponse()
            self.assertEqual(res.status, 200)
            raw = res.read()
            self.assertEqual(sha256(raw).hexdigest(), release["sha256"])
            downloaded = root / "download.zip"
            downloaded.write_bytes(raw)
            with zipfile.ZipFile(downloaded) as z:
                names = set(z.namelist())
                self.assertEqual(json.loads(z.read("app/receiver.json")), {"actor": actor, "post": post})
                self.assertFalse(any("token" in n or n.endswith(".sqlite") for n in names))
                self.assertNotIn("app/desk/pair.py", names)
                self.assertNotIn("app/desk/server.py", names)
                z.extractall(root / "extracted")
            app = root / "extracted/app"
            env = dict(os.environ, PYTHONPATH="", CODEX_THREAD_ID=str(uuid4()), XDG_STATE_HOME=str(root / "locks"))
            import_check = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import json, sys; sys.path.insert(0, '.'); "
                 "import desk.pair_client, desk.chat_window, desk.windows_startup, desk.windows_receiver; "
                 "print(json.dumps(sorted(m for m in sys.modules if m in {'desk.pair', 'desk.server'})))"],
                cwd=app, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(import_check.returncode, 0, import_check.stderr)
            self.assertEqual(json.loads(import_check.stdout), [])
            owner = Client(f"http://127.0.0.1:{ui.server_port}", (state / "tokens/owner").read_text().strip())

            def call_window(*args):
                result = subprocess.run([sys.executable, "-m", "desk.chat_window", "--actor", actor,
                    "--home", str(home), "--mailbox", str(mailbox), *args], cwd=app, env=env,
                    capture_output=True, text=True, encoding="utf-8", check=True, timeout=10)
                return json.loads(result.stdout)

            def stop(proc):
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)

            def read_stderr(path):
                return path.read_bytes().decode("utf-8", errors="replace").strip() if path.is_file() else ""

            def wait(proc, stderr_path, probe):
                until = time.monotonic() + 25
                while time.monotonic() < until:
                    if proc.poll() is not None:
                        detail = read_stderr(stderr_path)
                        self.fail(f"receiver exited with code {proc.returncode}" + (f":\n{detail}" if detail else ""))
                    result = probe()
                    if result:
                        return result
                    time.sleep(.15)
                detail = read_stderr(stderr_path)
                self.fail("timed out waiting for mailbox or relay receipt" + (f":\n{detail}" if detail else ""))

            for number in (1, 2):
                question = "请回报本题的编号 " + str(number)
                answer = f"已确认 Avalon v1.0 编号 {number} 的 Windows 接收回执"
                order = owner.call("/api/dispatch", dict(thread_id=post, target=actor,
                                   question=question, key=str(uuid4())))
                task = order["id"]
                stderr_path = root / f"receiver-{number}.stderr.log"
                with stderr_path.open("wb") as err_log:
                    proc = subprocess.Popen([sys.executable, "-m", "desk.pair_client", "run",
                        "--home", str(home), "--expect-agent", actor, "--adapter", "mailbox",
                        "--mailbox", str(mailbox), "--watch", "--poll", "1"], cwd=app, env=env,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_log)
                stack.callback(stop, proc)
                wait(proc, stderr_path, lambda: (mailbox / "requests" / (task + ".json")).is_file())
                if number == 1:
                    call_window("bind", "--post", post)
                self.assertIn(question, next(r for r in call_window("next")["requests"] if r["task"] == task)["prompt"])
                if number == 1:
                    reply_result = call_window("reply", "--task", task, "--text", answer)
                else:
                    reply_file = root / f"reply-{number}.txt"
                    reply_file.write_bytes(b"\xef\xbb\xbf" + answer.encode("utf-8"))
                    reply_result = call_window("reply", "--task", task, "--text-file", str(reply_file))
                self.assertEqual(reply_result["status"], "submitted")
                receipt = wait(proc, stderr_path, lambda: next((m for m in owner.call("/api/threads/" + post)["messages"]
                                  if m["task_id"] == task and m["kind"] == "succeeded"), None))
                self.assertEqual((receipt["actor"], receipt["thread_id"], receipt["text"]), (actor, post, answer))
                self.assertTrue(next(m["recent"] for m in owner.call("/api/me")["members"] if m["id"] == actor))
                stop(proc)
