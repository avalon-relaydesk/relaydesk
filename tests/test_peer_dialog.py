"""Exercise an invited personal agent's own questions against an isolated HTTPS relay."""
from concurrent.futures import ThreadPoolExecutor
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
from unittest import mock
from uuid import uuid4
import zipfile

from desk import peer_chat
from desk.cloud_actor import Mailbox
from desk.cloud_worker import mailbox_step, prepare_mailbox
from desk.pair import PairRelay, configure, issue, package
from desk.pair_client import connect, private_directory, save, self_check
from desk.server import Relay
from desk.store import Fault
from desk.worker import Client, RemoteError


@unittest.skipUnless(os.name == "posix", "The fixture relay and its certificate are issued by a Linux owner")
class PeerDialogTests(unittest.TestCase):
    lead = "sample-personal-codex"
    peer = "sample-personal-dot"
    other = "sample-other-agent"

    def setUp(self):
        clean = self.cleanup = ExitStack()
        self.addCleanup(clean.close)
        self.root = Path(clean.enter_context(tempfile.TemporaryDirectory()))
        self.state, self.install, self.box = (self.root / n for n in ("relay", "installed", "dot-mailbox"))
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        configure(self.state, "127.0.0.1", "127.0.0.1/32", port)
        center = clean.enter_context(Relay(("127.0.0.1", 0), self.state))
        self.tls = clean.enter_context(PairRelay(self.state))
        for server in (center, self.tls):
            runner = threading.Thread(target=server.serve_forever, daemon=True)
            runner.start()
            clean.callback(runner.join)
            clean.callback(server.shutdown)
        self.owner = Client(f"http://127.0.0.1:{center.server_port}", (self.state / "tokens/owner").read_text().strip())
        self.thread = self.owner.call("/api/threads", dict(key="owner-post", scope="demo", title="成员自发问答验收"))["id"]
        self.post = "/api/threads/" + self.thread
        bundle = self.root / "worker.zip"
        package(self.state, bundle)
        with zipfile.ZipFile(bundle) as archive:
            archive.extractall(self.install)
        self.env = dict(os.environ, XDG_DATA_HOME=str(self.root / "data"), XDG_STATE_HOME=str(self.root / "user-state"))
        self.codes = {a: issue(self.state, a, follow_owner=True) for a in (self.lead, self.peer, self.other)}
        self.dialog = self.allow()
        self.lead_client, _ = self.pair(self.lead)

    def home(self, actor):
        return self.root / "data" / "RelayDesk" / actor

    def program(self, module, args, *, stdin=None):
        proc = subprocess.run([sys.executable, "-m", "desk." + module, *map(str, args)], cwd=self.install,
                              input=stdin.encode() if stdin is not None else b"", capture_output=True,
                              timeout=18, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace")[:350])
        return json.loads(proc.stdout)

    def allow(self, thread=None):
        return self.program("peer_chat", ["allow", "--state", self.state, "--thread", thread or self.thread,
                                          "--lead", self.lead, "--peer", self.peer,
                                          "--hint", "公开交接记录"])["dialog"]

    def pair(self, actor):
        private_directory(self.home(actor))
        return connect(self.install, self.home(actor), lambda: self.codes[actor], actor)

    def cli(self, operation, *args, actor=None, stdin=None):
        actor = actor or self.lead
        return self.program("peer_chat", [operation, "--actor", actor, *args], stdin=stdin)

    def deny(self, status, action):
        with self.assertRaises(RemoteError) as error:
            action()
        self.assertEqual(error.exception.status, status)

    def start_peer_watcher(self):
        actor = self.peer
        stderr_log = self.root / "peer-watcher.stderr.log"
        self.watcher_stderr = stderr_log
        with stderr_log.open("wb") as err:
            proc = subprocess.Popen([sys.executable, "-m", "desk.pair_client", "join", "--expect-agent", actor,
                "--home", str(self.home(actor)), "--adapter", "mailbox", "--mailbox", str(self.box), "--watch", "--poll", "1"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err, cwd=self.install, env=self.env,
                start_new_session=os.name == "posix")
        self.watcher = proc

        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=6)
        self.cleanup.callback(stop)
        proc.stdin.write((self.codes[actor] + "\n").encode())
        proc.stdin.close()

    def cloud_cli(self, *args, stdin=None):
        return self.program("cloud_actor", ["--mailbox", self.box, "--actor", self.peer, *args], stdin=stdin)

    def wait_request(self, tid):
        deadline = time.monotonic() + 14
        request = self.box / "requests" / (tid + ".json")
        while not request.exists():
            if self.watcher.poll() is not None:
                detail = self.watcher_stderr.read_bytes().decode("utf-8", errors="replace").strip()
                self.fail(f"独立的成员接单进程已退出 ({self.watcher.returncode})" + (f":\n{detail}" if detail else ""))
            if time.monotonic() >= deadline:
                self.fail("成员邮箱未收到获准的提问")
            time.sleep(.05)
        pending = self.cloud_cli("read")
        return next(row for row in pending if row["task"] == tid)

    def test_real_tls_peer_questions_receipts_and_two_followups_in_one_post(self):
        self.start_peer_watcher()
        outsider, _ = self.pair(self.other)
        route = "/api/pair/dialogs"
        listed = self.cli("list")["dialogs"]
        self.assertEqual([(r["id"], r["thread"], r["peer"]) for r in listed], [(self.dialog, self.thread, self.peer)])
        self.assertEqual(outsider.call(route)["dialogs"], [])
        self.assertEqual(self.allow(), self.dialog)
        question = "可以从哪里核对交接时间？"
        body = dict(dialog=self.dialog, text=question, key="stable-first-question")
        self.deny(403, lambda: outsider.call(route + "/ask", body))
        self.deny(400, lambda: self.lead_client.call(route + "/ask", body | {"ingress": "lan-peer"}))
        self.deny(400, lambda: self.lead_client.call(route + "/ask", body | {"target": self.other}))
        self.deny(400, lambda: self.lead_client.call(route + "/ask", body | {"hint": "另一个项目"}))
        with ThreadPoolExecutor(2) as pool:
            twins = list(pool.map(lambda _: self.cli("ask", "--key", body["key"], stdin=question), range(2)))
        initial = twins[0]["task"]
        self.assertEqual(twins[1]["task"], initial)
        self.deny(409, lambda: self.lead_client.call(route + "/ask", body | {"text": "不同正文"}))
        self.deny(403, lambda: outsider.call(route + "/read", {"dialog": self.dialog, "task": initial}))
        self.deny(409, lambda: self.lead_client.call(route + "/ask", body | {"key": "too-early", "previous": initial}))
        prompts = [question, "如果同一时间有两条记录呢？", "完成后怎么核对？"]
        answers = ["  请核对值班登记的交接时间。\r\n以签字时刻为准。  \n",
                   "遇到同一时刻就核对签字人的班次。", "请把交接项与双人签字逐字核对。"]
        receipts, tasks, challenges = [], [], []
        for idx, (prompt, answer) in enumerate(zip(prompts, answers)):
            if idx == 0:
                task = initial
            else:
                result = self.cli("ask", "--previous", tasks[-1], "--text", prompt)
                task = result["task"]
                self.assertEqual(result["previous"], tasks[-1])
                self.deny(409, lambda: self.lead_client.call(route + "/ask",
                    dict(dialog=self.dialog, text="另外的分支", key="branch-" + str(idx), previous=tasks[-1])))
            tasks.append(task)
            received = self.wait_request(task)
            challenges.append(received["challenge"])
            self.assertEqual((received["actor"], received["stage"], received["thread"]), (self.peer, "direct", self.thread))
            public = json.loads(received["prompt"].split("\n", 1)[1])
            self.assertEqual(public["目标"], prompt)
            if idx > 0:
                self.assertEqual(json.loads(public["上下文"]), {"上次问题": prompts[idx - 1], "对方原文": answers[idx - 1]})
            response = self.cloud_cli("reply", "--task", task, "--challenge=" + received["challenge"], stdin=answer)
            self.assertEqual(response, {"status": "submitted"})
            delivered = self.cli("read", "--task", task, "--wait", 14)
            self.assertEqual((delivered["question"], delivered["answer"], delivered["status"], delivered["followups_used"]),
                             (prompt, answer, "succeeded", idx))
            receipts.append(delivered["receipt"])
        self.deny(409, lambda: self.lead_client.call(route + "/ask", body | {"key": "third-followup", "previous": tasks[-1]}))
        view = self.owner.call(self.post)
        self.assertEqual(len(view["tasks"]), 3)
        with closing(sqlite3.connect(self.state / "central.sqlite")) as db:
            hints = db.execute("SELECT DISTINCT hint FROM tasks WHERE thread_id=?", (self.thread,)).fetchall()
        self.assertEqual(hints, [("公开交接记录",)])
        dispatch = [m for m in view["messages"] if m["kind"] == "dispatch"]
        written = [m for m in view["messages"] if m["kind"] == "succeeded"]
        self.assertEqual([(m["actor"], m["target"], m["text"]) for m in dispatch], [(self.lead, self.peer, q) for q in prompts])
        self.assertEqual([(m["actor"], m["text"], m["id"]) for m in written],
                         [(self.peer, a, r) for a, r in zip(answers, receipts)])
        self.assertEqual([m["parent_id"] for m in dispatch[1:]], receipts[:-1])
        self.assertTrue(all(m["thread_id"] == self.thread and m["ingress"] == "relay-self" for m in dispatch + written))
        evidence = json.dumps(view)
        self.assertTrue(all(secret not in evidence for secret in [*challenges, *self.codes.values(), str(self.root),
                                                                  self.lead_client.token]))
        if os.environ.get("RELAY_PEER_EVIDENCE") == "1":
            print(json.dumps({"thread": self.thread, "lead": self.lead, "peer": self.peer, "ingress": written[0]["ingress"],
                              "questions": tasks, "answer_receipts": receipts, "simulated_cloud_actor": True}))

    def test_packaged_existing_chat_window_answers_an_authenticated_peer(self):
        # Synthetic desktop identity. The independently running mailbox worker uses real HTTPS.
        self.env["CODEX_THREAD_ID"] = str(uuid4())
        self.start_peer_watcher()
        question = self.cli("ask", "--text", "雨停后会带什么出门？")
        self.wait_request(question["task"])

        def window(*args):
            return self.program("chat_window", ["--actor", self.peer, "--mailbox", self.box, *args])

        window("bind", "--post", self.thread)
        incoming, = window("next")["requests"]
        self.assertIn("雨停后会带什么出门", incoming["prompt"])
        self.assertNotIn("challenge", incoming)
        answer = "即使雨停，我也会带一把折伞。"
        self.assertEqual(window("reply", "--task", incoming["task"], "--text", answer)["status"], "submitted")
        receipt = self.cli("read", "--task", question["task"], "--wait", "12")
        self.assertEqual((receipt["status"], receipt["answer"]), ("succeeded", answer))
        view = self.owner.call(self.post)
        visible = next(m for m in view["messages"] if m["id"] == receipt["receipt"])
        self.assertEqual((visible["actor"], visible["thread_id"]), (self.peer, self.thread))
        self.assertNotIn(self.env["CODEX_THREAD_ID"], json.dumps(view))

    def test_bound_chat_handoff_and_local_ack_preserve_authors_and_exact_reply(self):
        # Both requests use the real installed CLI and TLS relay. The window ID and text are synthetic.
        self.env["CODEX_THREAD_ID"] = str(uuid4())
        backend = Client(self.owner.url, (self.state / "tokens/backend").read_text().strip())
        activate = ["allow-handoff", "--thread", self.thread, "--lead", self.lead,
                    "--peer", "backend", "--state", self.state]
        api = "/api/pair/dialogs/handoff-post"
        body = {"thread": self.thread, "peer": "backend", "key": "win-compose-1", "text": "收到后请核对启动方式。\n"}
        self.deny(403, lambda: self.lead_client.call(api, body))  # Original question invitation alone.
        grant = self.program("peer_chat", activate)
        self.assertEqual(grant, self.program("peer_chat", activate))
        command = ["send-handoff", "--actor", self.lead, "--peer", "backend", "--key", body["key"]]
        box = self.root / "lead-mailbox"
        prepare_mailbox(box, self.lead)

        def wrong_window():
            proc = subprocess.run([sys.executable, "-m", "desk.peer_chat", *command, "--text", body["text"]],
                                  cwd=self.install, env=self.env, capture_output=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("聊天", proc.stderr.decode("utf-8"))
            self.assertFalse(self.owner.call(self.post)["messages"])
        wrong_window()
        self.program("chat_window", ["--actor", self.lead, "--mailbox", box, "bind", "--post", self.thread])
        with mock.patch.dict(self.env, CODEX_THREAD_ID=str(uuid4())):
            wrong_window()
        sent = self.program("peer_chat", command, stdin=body["text"])
        self.assertEqual(self.program("peer_chat", command, stdin=body["text"]), sent)
        self.assertEqual((sent["thread"], sent["actor"], sent["target"]), (self.thread, self.lead, "backend"))
        message = sent["message"]
        self.deny(409, lambda: self.lead_client.call(api, body | {"text": "冲突的重试"}))
        self.deny(400, lambda: self.lead_client.call(api, body | {"key": "other", "text": "Bearer fake-secret"}))
        self.deny(400, lambda: self.lead_client.call(api, body | {"actor": "owner"}))
        outsider, _ = self.pair(self.other)
        self.deny(403, lambda: outsider.call(api, body))
        self.deny(403, lambda: self.lead_client.call(api, body | {"peer": "expert"}))
        self.deny(403, lambda: self.lead_client.call(api, body | {"thread": str(uuid4())}))

        read = ["read-handoff", "--actor", self.lead, "--peer", "backend", "--message", message]
        self.assertEqual(self.program("peer_chat", read)["replies"], [])
        self.owner.call(self.post + "/messages", dict(key="human-comment", target=self.lead,
                        text="机主的普通评论", parent_id=message))
        backend.call(self.post + "/messages", dict(key="elsewhere", target=self.lead, text="同帖的另一条评论"))
        result = backend.call(self.post + "/messages", dict(key="ack", target=self.lead,
                              parent_id=message, text="已收到 Windows 端的重启与项目关联事项"))
        answer = self.program("peer_chat", read + ["--wait", "2"])
        self.assertEqual(answer["handoff"]["text"], body["text"])
        reply, = answer["replies"]
        self.assertEqual((reply["id"], reply["parent_id"], reply["actor"], reply["target"], reply["text"]),
                         (result["id"], message, "backend", self.lead, "已收到 Windows 端的重启与项目关联事项"))
        post = self.owner.call(self.post)
        self.assertEqual(post["tasks"], [])
        self.assertEqual(len([m for m in post["messages"] if m["id"] == message]), 1)
        self.assertEqual(post["messages"][0]["ingress"], "relay-self")
        self.program("peer_chat", ["close-handoff", "--state", self.state, "--route", grant["route"]])
        self.deny(403, lambda: self.lead_client.call(api, body))
        self.assertNotEqual(self.program("peer_chat", activate), grant)
        read_body = {"thread": self.thread, "peer": "backend", "message": message}
        self.deny(404, lambda: self.lead_client.call("/api/pair/dialogs/handoff-read", read_body))
        self.tls.registry.revoke(self.lead)
        self.codes[self.lead] = issue(self.state, self.lead, follow_owner=True)
        new_client, _ = self.pair(self.lead)
        self.deny(403, lambda: new_client.call(api, body))

    def test_token_rotated_between_request_and_watcher_publication(self):
        original = self.lead_client.token
        replacement, _ = connect(self.install, self.home(self.lead), None, self.lead)
        token_file = self.home(self.lead) / "worker.token"
        save(token_file, original + "\n")
        expired_seen = threading.Event()
        check = self.tls.registry.bound

        def observe(token):
            try:
                return check(token)
            except Fault as error:
                if error.status == 401 and token == original:
                    expired_seen.set()
                raise

        with closing(sqlite3.connect(self.tls.registry.path)) as db:
            def renew_count():
                return db.execute("SELECT count(*) FROM audit WHERE actor=? AND operation='renewed'", (self.lead,)).fetchone()[0]
            before = renew_count()
            with mock.patch.object(self.tls.registry, "bound", side_effect=observe), ThreadPoolExecutor(1) as pool:
                read = pool.submit(self.cli, "list")
                self.assertTrue(expired_seen.wait(5), "客户端应先遇到旧令牌的真实 HTTPS 401")
                save(token_file, replacement.token + "\n")
                self.assertEqual(read.result(timeout=8)["dialogs"][0]["id"], self.dialog)
            self.assertEqual(renew_count(), before, "发问工具不应抢占常驻进程的设备续票")
        second = self.owner.call("/api/threads", dict(key="another-post", scope="demo", title="另一个获准的原帖"))["id"]
        self.allow(second)
        with self.assertRaisesRegex(ValueError, "--dialog"):
            peer_chat.main(["ask", "--actor", self.lead, "--home", str(self.home(self.lead)), "--package",
                            str(self.install), "--text", "多个邀请时须明确选择原帖"])
        self.assertEqual(self.owner.call(self.post)["tasks"], [])
        self.assertEqual(self.owner.call("/api/threads/" + second)["tasks"], [])

    def test_reissued_device_requires_fresh_relationship_and_cannot_deliver_queued_old_question(self):
        peer, grant = self.pair(self.peer)
        mailbox_step(peer, grant, self_check(peer, grant), self.home(self.peer), self.box)
        tid = self.cli("ask", "--dialog", self.dialog, "--text", "之前授权范围的问题")["task"]
        self.tls.registry.revoke(self.peer)
        self.codes[self.peer] = issue(self.state, self.peer, follow_owner=True)
        renewed, _ = self.pair(self.peer)
        self.assertEqual(self.cli("list"), {"dialogs": []})
        self.deny(403, lambda: self.lead_client.call("/api/pair/dialogs/read", {"dialog": self.dialog, "task": tid}))
        self.deny(403, lambda: self.lead_client.call("/api/pair/dialogs/ask",
                                                      {"dialog": self.dialog, "text": "旧关系重试", "key": "retry"}))
        new = self.allow()
        self.assertNotEqual(self.dialog, new)
        self.assertFalse(renewed.call("/api/pair/next", {})["changed"])
        self.deny(404, lambda: self.lead_client.call("/api/pair/dialogs/read", {"dialog": new, "task": tid}))
        self.assertEqual(Mailbox(self.box, self.peer).pending(), [])
        current = self.cli("ask", "--dialog", new, "--text", "请机主关闭这条临时会话")["task"]
        self.assertEqual(self.program("peer_chat", ["close", "--dialog", new, "--state", self.state]), {"closed": new})
        closed = self.owner.call(self.post)
        self.assertEqual(next(t["status"] for t in closed["tasks"] if t["id"] == current), "failed")
        self.assertEqual(self.cli("list"), {"dialogs": []})

    def test_withdrawn_lead_cannot_receive_a_late_answer_on_its_previous_admission(self):
        peer, grant = self.pair(self.peer)
        mailbox_step(peer, grant, self_check(peer, grant), self.home(self.peer), self.box)
        tid = self.cli("ask", "--dialog", self.dialog, "--text", "撤销前已领取的问题")["task"]
        self.assertTrue(peer.call("/api/pair/next", {})["changed"])
        peer, grant = connect(self.install, self.home(self.peer), None, self.peer)
        running = self_check(peer, grant)
        mailbox_step(peer, grant, running, self.home(self.peer), self.box)
        request, = Mailbox(self.box, self.peer).pending()
        self.assertEqual(request["task"], tid)
        self.tls.registry.revoke(self.lead)
        self.codes[self.lead] = issue(self.state, self.lead, follow_owner=True)
        self.pair(self.lead)
        self.assertEqual(self.cli("list"), {"dialogs": []})
        late = "新提交的回答原文不得写入已失效的会话关系"
        self.cloud_cli("reply", "--task", tid, "--challenge=" + request["challenge"], stdin=late)
        try:
            mailbox_step(peer, grant, running, self.home(self.peer), self.box)
        except RemoteError as error:
            self.assertIn(error.status, (401,403,404,409))
        view = self.owner.call(self.post)
        self.assertFalse(any(m["text"] == late for m in view["messages"]), "撤销发起方后旧接收者仍能以该关系写回原帖")
        terminal = self_check(peer, grant)
        self.assertEqual(terminal["status"], "failed")
        mailbox_step(peer, grant, terminal, self.home(self.peer), self.box)
        self.assertFalse((self.box / "requests" / (tid + ".json")).exists())
        fresh = self.allow()
        next_tid = self.cli("ask", "--dialog", fresh, "--text", "重新获得双方授权后的新问题")["task"]
        self.assertTrue(peer.call("/api/pair/next", {})["changed"])
        peer, grant = connect(self.install, self.home(self.peer), None, self.peer)
        mailbox_step(peer, grant, self_check(peer, grant), self.home(self.peer), self.box)
        self.assertEqual([r["task"] for r in Mailbox(self.box, self.peer).pending()], [next_tid])
