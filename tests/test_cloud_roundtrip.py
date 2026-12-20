"""Follow a human consultation through two installed TLS clients and a simulated personal agent."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile

from desk.pair import PairRelay, configure, issue, package
from desk.server import Relay
from desk.worker import Client


@unittest.skipUnless(os.name == "posix", "The isolated relay host in this test runs Linux")
class CloudRoundtripTests(unittest.TestCase):
    def test_two_paired_workers_exchange_exact_cloud_reply_in_original_thread(self):
        live = os.environ.get("RELAY_CLOUD_LIVE_CODEX") == "1"
        adapter = "codex" if live else "fixture"
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
            state, box, install = root / "relay", root / "mailbox", root / "installed"
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            configure(state, "127.0.0.1", "127.0.0.1/32", port)
            center = cleanup.enter_context(Relay(("127.0.0.1", 0), state))
            tls = cleanup.enter_context(PairRelay(state))
            for server in (center, tls):
                runner = threading.Thread(target=server.serve_forever, daemon=True)
                runner.start()
                cleanup.callback(runner.join)
                cleanup.callback(server.shutdown)
            bundle = root / "worker.zip"
            package(state, bundle)
            with zipfile.ZipFile(bundle) as archive:
                archive.extractall(install)

            owner = Client(f"http://127.0.0.1:{center.server_port}", (state / "tokens/owner").read_text().strip())
            actors = ["sample-lead", "sample-cloud"]
            codes = [issue(state, actor, follow_owner=True) for actor in actors]
            devices = []
            def stop_device(proc):
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=10)
            def wait(label, probe):
                deadline = time.monotonic() + (210 if live else 25)
                while time.monotonic() < deadline:
                    self.assertTrue(all(p.poll() is None for p in devices), "配对进程提前结束：" + label)
                    result = probe()
                    if result:
                        return result
                    time.sleep(.15)
                self.fail("等待超时：" + label)

            for actor, code in zip(actors, codes):
                home = root / actor
                env = dict(os.environ, XDG_STATE_HOME=str(root / (actor + "-user")))
                options = ["--adapter", "mailbox", "--mailbox", str(box)] if actor == "sample-cloud" else ["--adapter", adapter]
                args = [sys.executable, "-m", "desk.pair_client", "join", "--home", str(home),
                        "--expect-agent", actor, "--watch", "--poll", "1", *options]
                proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        cwd=install, env=env, start_new_session=True)
                cleanup.callback(stop_device, proc)
                devices.append(proc)
                proc.stdin.write((code + "\n").encode())
                proc.stdin.close()
            def both_paired():
                roster = {m["id"]: m.get("pairing_status") for m in owner.call("/api/me")["members"]}
                return all(roster.get(actor) == "paired" for actor in actors)
            wait("两台设备分别完成配对", both_paired)
            thread = owner.call("/api/threads", {"scope": "demo", "key": "post", "title": "跨端公开版本核查"})["id"]
            route = "/api/threads/" + thread
            root_task = owner.call(route + "/tasks", dict(target=actors[0], peer=actors[1], goal="核对双方的版本",
                                   hint="relay-sample", key="request", action="inspect", version="v1",
                                   context="向对方问清版本，在最终回复逐字保留对方写出的验收短语。",
                                   acceptance="说明版本及验收短语。"))["id"]
            actor_cli = [sys.executable, "-m", "desk.cloud_actor", "--mailbox", str(box), "--actor", actors[1]]
            def pending():
                if not (box / "requests").is_dir() or not any((box / "requests").glob("*.json")):
                    return None
                command = subprocess.run([*actor_cli, "read"], cwd=install, capture_output=True, timeout=10)
                self.assertEqual(command.returncode, 0, "云端角色无法读取自己的公开请求")
                return json.loads(command.stdout)
            request, = wait("云端角色收到真实提问", pending)
            self.assertEqual((request["actor"], request["stage"], request["thread"]), (actors[1], "answer", thread))
            ask, = [m for m in owner.call(route)["messages"] if m["kind"] == "succeeded"]
            self.assertEqual(ask["actor"], actors[0])
            self.assertEqual(json.loads(request["prompt"].split("\n", 1)[1])["对方提问"], ask["text"])

            phrase = "sample-proof-" + secrets.token_hex(5)
            answer = "  云端材料记载版本为 7.4.2。\r\n验收短语 " + phrase + "  \n"
            send = [*actor_cli, "reply", "--task", request["task"], "--challenge=" + request["challenge"]]
            posted = subprocess.run(send, cwd=install, input=answer.encode(), capture_output=True, timeout=10)
            self.assertEqual(posted.returncode, 0, posted.stderr.decode("utf-8", "replace"))
            self.assertEqual(json.loads(posted.stdout), {"status": "submitted"})
            def finished():
                view = owner.call(route)
                root_job = next(t for t in view["tasks"] if t["id"] == root_task)
                if root_job["status"] == "failed":
                    self.fail("三阶段会商已中止，请检查所选适配器")
                return view if root_job["status"] == "succeeded" else None
            view = wait("牵头方读取云端原文并总结", finished)
            receipts = [m for m in view["messages"] if m["kind"] == "succeeded"]
            self.assertEqual([m["actor"] for m in receipts], [actors[0], actors[1], actors[0]])
            self.assertTrue(all(m["thread_id"] == thread for m in receipts))
            self.assertEqual((receipts[1]["task_id"], receipts[1]["text"]), (request["task"], answer))
            summary = next(t for t in view["tasks"] if t["id"] == root_task)
            self.assertEqual(summary["discussion"]["answer"], answer)
            self.assertIn(phrase, receipts[-1]["text"])
            self.assertEqual(len(view["tasks"]), 3)
            published = json.dumps(view, ensure_ascii=False)
            private = [request["challenge"], str(root), *codes,
                       *((root / a / "worker.token").read_text().strip() for a in actors)]
            self.assertTrue(all(s not in published for s in private), "共享原帖含本地路径、票据或私有挑战值")
            if os.environ.get("RELAY_CLOUD_EVIDENCE") == "1":
                print(json.dumps(dict(adapter=adapter, simulated_cloud_author=True, thread=thread, task=root_task,
                                      receipts=[dict(actor=m["actor"], at=m["at"], message_id=m["id"]) for m in receipts],
                                      preserved_format=True, matched_summary=True), ensure_ascii=False), flush=True)
