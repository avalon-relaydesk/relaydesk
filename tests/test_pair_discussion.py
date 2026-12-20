"""Exercise the installed, outbound watcher against actual private TLS and human dispatch."""
from contextlib import ExitStack, closing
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
import unittest
import zipfile

from desk.pair import PairRelay, configure, issue, package
from desk.server import Relay
from desk.worker import Catalog, Client, Journal, RemoteError, Worker


@unittest.skipIf(os.name == "nt", "The private relay host runs Linux")
class PairedDiscussionTests(unittest.TestCase):
    def test_watch_answers_later_human_question_and_excludes_other_work(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            state = root / "relay"
            configure(state, "127.0.0.1", "127.0.0.1/32", port)
            paired = cleanup.enter_context(PairRelay(state))
            center = cleanup.enter_context(Relay(("127.0.0.1", 0), state))
            for server in (paired, center):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                cleanup.callback(thread.join)
                cleanup.callback(server.shutdown)
            url = "http://127.0.0.1:" + str(center.server_port)

            def local(actor):
                return Client(url, (state / "tokens" / actor).read_text().strip())

            owner = local("owner")
            endpoint = "/api/threads/" + owner.call("/api/threads", dict(
                key="open", title="合成版本会商", scope="demo"))["id"]
            payload = dict(target="guest", goal="核对版本", hint="relay-sample", action="inspect",
                           version="v1", acceptance="给出依据")
            old = owner.call(endpoint + "/tasks", payload | {"key": "before-owner-authorization"})
            code = issue(state, "guest", follow_owner=True)
            issue(state, "single-reader")
            roster = {m["id"]: m for m in owner.call("/api/me")["members"]}
            self.assertEqual(roster["guest"]["name"], "云端成员")
            self.assertEqual(roster["guest"]["pairing_status"], "pending")
            self.assertEqual(roster["single-reader"]["pairing_policy"], "single")
            with self.assertRaises(RemoteError) as denied:
                owner.call(endpoint + "/tasks", payload | {"key": "single", "target": "backend", "peer": "single-reader"})
            self.assertEqual(denied.exception.status, 403)

            protected = owner.call(endpoint + "/tasks", payload | {"key": "sensitive", "action": "release"})
            decision = next(m["id"] for m in owner.call(endpoint)["messages"]
                            if m["kind"] == "decision" and m["task_id"] == protected["id"])
            owner.call("/api/tasks/" + protected["id"] + "/decision", dict(key="approve-fixture", action="release",
                       version="v1", approve=True, decision_id=decision))

            assigned = owner.call(endpoint + "/tasks", payload | {"key": "foreign-parent", "target": "expert"})
            expert = local("expert")
            lease = expert.call("/api/tasks/" + assigned["id"] + "/claim", {})["task"]["lease"]
            foreign = expert.call(endpoint + "/tasks", payload | {"key": "foreign-child", "parent_id": assigned["message_id"],
                                                               "lease": lease})
            bundle, install = root / "code.zip", root / "client-code"
            package(state, bundle)
            with zipfile.ZipFile(bundle) as archive:
                archive.extractall(install)
            home = root / "peer-state"
            env = dict(os.environ, XDG_STATE_HOME=str(root / "user-state"))
            base = [sys.executable, "-m", "desk.pair_client"]
            setup = subprocess.run([*base, "join", "--home", str(home), "--adapter", "fixture"], cwd=install,
                                   env=env, input=code+"\n", text=True, capture_output=True, timeout=25,
                                   start_new_session=True)
            self.assertEqual(setup.returncode, 0)
            sample = root / "peer-project"
            sample.mkdir()
            (sample / "relay-fixture.json").write_text(json.dumps({"name": "relay-sample", "version": "9.8.7"}))
            catalog = root / "peer-catalog.json"
            catalog.write_text(json.dumps({"projects": [{"scope": "demo", "alias": "relay-sample", "path": str(sample),
                                               "discussion_files": ["relay-fixture.json"]}]}))
            adapter = os.getenv("RELAY_PAIR_LIVE_ADAPTER", "fixture")
            self.assertIn(adapter, {"fixture", "codex", "hermes"})
            log = cleanup.enter_context(tempfile.TemporaryFile(mode="w+", encoding="utf-8"))
            watcher = subprocess.Popen([*base, "run", "--watch", "--poll", "1", "--adapter", adapter,
                                        "--catalog", str(catalog), "--home", str(home)], cwd=install, env=env,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
            def stop():
                if watcher.poll() is None:
                    watcher.terminate()
                watcher.wait(timeout=10)
            cleanup.callback(stop)

            job = owner.call(endpoint + "/tasks", payload | {"key": "actual-consultation", "target": "backend",
                                                          "peer": "guest"})
            journal = Journal(root / "lead.sqlite", "backend", url)
            cleanup.callback(journal.db.close)
            leader = Worker(local("backend"), "backend", Catalog(Path(__file__).resolve().parents[1] / "fixtures/catalog.json"),
                            journal)
            self.assertTrue(leader.once())
            deadline = time.monotonic() + (25 if adapter == "fixture" else 210)
            while time.monotonic() < deadline:
                view = owner.call(endpoint)
                answer = next(t for t in view["tasks"] if t.get("discussion", {}).get("stage") == "answer")
                if answer["status"] in {"succeeded", "failed", "decision"} or watcher.poll() is not None:
                    break
                time.sleep(.25)
            self.assertEqual(answer["status"], "succeeded", "配对设备没有回到原帖，请核对实际模型连接与工作日志")
            self.assertTrue(leader.once())
            view = owner.call(endpoint)
            root_task = next(t for t in view["tasks"] if t["id"] == job["id"])
            self.assertEqual(root_task["status"], "succeeded")
            finals = [m for m in view["messages"] if m["kind"] == "succeeded"]
            self.assertEqual([m["actor"] for m in finals], ["backend", "guest", "backend"])
            self.assertIn("9.8.7", finals[1]["text"])
            self.assertIn(finals[1]["text"], finals[2]["text"])
            for untouched in (old, protected, foreign):
                row = next(t for t in view["tasks"] if t["id"] == untouched["id"])
                self.assertEqual(row["status"], "queued")
            with closing(sqlite3.connect(paired.registry.path)) as db:
                rotations = db.execute("SELECT COUNT(*) FROM audit WHERE operation='renewed' AND actor='guest'").fetchone()[0]
            time.sleep(2.1)
            with closing(sqlite3.connect(paired.registry.path)) as db:
                self.assertEqual(rotations, db.execute("SELECT COUNT(*) FROM audit WHERE operation='renewed' AND actor='guest'").fetchone()[0])
            paired.registry.revoke("guest")
            self.assertEqual(watcher.wait(timeout=8), 3)
            roster = {m["id"]: m for m in owner.call("/api/me")["members"]}
            self.assertEqual(roster["guest"]["pairing_status"], "revoked")
            if os.getenv("RELAY_PAIR_EVIDENCE"):
                print(json.dumps({"adapter": adapter, "thread": view["id"], "root": job["id"], "peer_task": answer["id"],
                                  "question": finals[0]["text"], "peer_reply": finals[1]["text"],
                                  "summary": finals[2]["text"], "receipts": [m["id"] for m in finals],
                                  "finished": root_task["finished_at"], "watcher_revoked_exit": watcher.returncode},
                                 ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
