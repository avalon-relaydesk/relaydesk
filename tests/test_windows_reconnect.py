"""Offline fixtures for recovering an existing per-user Windows pairing."""
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
import zipfile

from desk.chat_window import SCHEMA
from desk.pair_client import private_directory
from probes import windows_reconnect as reconnect


def digest(value):
    return hashlib.sha256(value).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value), encoding="utf-8")


class ProjectEntryTests(unittest.TestCase):
    def test_native_session_and_expected_project_required_before_reading_device_or_writing(self):
        with tempfile.TemporaryDirectory() as name:
            project = Path(name).resolve()
            config = {"project_sha256": digest(str(project).casefold().encode("utf-8"))}
            with patch.object(Path, "cwd", return_value=project):
                with patch.dict(os.environ, {"CODEX_THREAD_ID": ""}):
                    with self.assertRaisesRegex(ValueError, "原生 Codex"):
                        reconnect.project_action(None, project, project, config)
                with patch.dict(os.environ, {"CODEX_THREAD_ID": str(uuid4())}):
                    with self.assertRaisesRegex(ValueError, "项目根目录"):
                        reconnect.project_action(None, project, project, {"project_sha256": "0" * 64})
                    self.assertEqual(reconnect.project_session(config), project)
            self.assertEqual(list(project.iterdir()), [])

    def test_project_receiver_checks_outer_program_before_extracting_the_device_runtime(self):
        with tempfile.TemporaryDirectory() as name:
            project = Path(name).resolve()
            client = project / "foreground_mailbox.py"
            client.write_text("raise RuntimeError('unexpected import')", encoding="utf-8")
            with patch.object(reconnect, "project_session", return_value=project):
                with self.assertRaisesRegex(ValueError, "不属于此恢复包"):
                    reconnect.project_action(None, project, project, {"foreground_sha256": "0" * 64})
            self.assertEqual(list(project.iterdir()), [client])


class ReconnectDeviceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve() / "AppData with spaces"
        self.actor = "example-peer"
        self.post = str(uuid4())
        self.url = "https://127.0.0.1:8767"
        self.ca = digest(b"fixture CA")
        self.devices = self.base / "RelayDesk"
        self.default_box = self.base / "RelayDesk-mailboxes" / self.actor
        self.startup = self.base / "RelayDesk-startup" / self.actor / "client.json"

    def device(self, name, **changes):
        home = self.devices / name
        home.parent.mkdir(parents=True, exist_ok=True)
        private_directory(home)
        device = {"actor": self.actor, "url": self.url, "ca_hash": self.ca,
                  "device": secrets.token_urlsafe(32)} | changes
        write_json(home / "device.json", device)
        (home / "worker.token").write_text(secrets.token_urlsafe(32), encoding="ascii")
        return home

    def mark(self, mailbox):
        write_json(mailbox / ".relaydesk-member.json", {"v": 1, "actor": self.actor})
        for child in ("requests", "replies"):
            (mailbox / child).mkdir(mode=0o700, exist_ok=True)

    def bind(self, home, post=None, device=None, mailbox=None):
        box = mailbox or self.default_box
        self.mark(box)
        saved = json.loads((home / "device.json").read_text(encoding="utf-8"))
        window_hash = digest(str(uuid4()).encode())
        with closing(sqlite3.connect(home / "chat-window.sqlite")) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO binding(slot,window,device,post,mailbox) VALUES (1,?,?,?,?)",
                       (window_hash, digest((device or saved["device"]).encode()), post or self.post, str(box)))
        return window_hash

    def discover(self):
        return reconnect.candidates(self.base, self.actor, self.url, self.ca, self.post)

    def test_no_startup_manual_device_only_and_empty_default_do_not_change_credentials(self):
        (self.devices / self.actor).mkdir(parents=True)
        home = self.device(self.actor + "-device2")
        files = {p: p.read_bytes() for p in home.iterdir()}
        found, configured = self.discover()
        self.assertIsNone(configured)
        self.assertEqual([item.home for item in found], [home])
        self.assertFalse(found[0].bound)
        self.assertEqual(found[0].mailbox, self.default_box)
        self.assertEqual(files, {p: p.read_bytes() for p in home.iterdir()})
        self.assertFalse(self.startup.exists())

    def test_saved_startup_preserves_custom_device_and_mailbox_paths(self):
        custom = self.device(self.base / "原设备 A&B (legacy)")
        mailbox = self.base / "收件 & 信箱"
        self.mark(mailbox)
        write_json(self.startup, {"runtime": str(self.base / "previous version" / "worker.pyz"),
                                 "home": str(custom), "mailbox": str(mailbox)})
        devices, configured = self.discover()
        self.assertEqual(configured, custom)
        self.assertEqual([(d.home, d.mailbox) for d in devices], [(custom, mailbox)])

    def test_matching_original_binding_selects_device_even_if_other_directory_is_default(self):
        self.device(self.actor)
        home = self.device(self.actor + "-device2")
        mailbox = self.base / "selected mailbox"
        window = self.bind(home, mailbox=mailbox)
        found, _ = self.discover()
        ask = Mock(side_effect=AssertionError("Only one device is bound to this post"))
        selected = reconnect.choose(found, ask)
        self.assertEqual((selected.home, selected.mailbox, selected.window, selected.bound),
                         (home, mailbox, window, True))
        ask.assert_not_called()

    def test_equal_evidence_requires_a_local_selection_without_printing_credentials(self):
        homes = [self.device(name) for name in (self.actor, self.actor + "-device2")]
        for bound in (False, True):
            with self.subTest(bound=bound):
                if bound:
                    for home in homes:
                        self.bind(home)
                candidates, _ = self.discover()
                self.assertEqual(len(candidates), 2)
                ask = Mock(return_value="2")
                output = io.StringIO()
                with redirect_stdout(output):
                    selected = reconnect.choose(candidates, ask)
                ask.assert_called_once()
                self.assertEqual(selected, candidates[1])
                for home in homes:
                    self.assertNotIn((home / "worker.token").read_text(), output.getvalue())
                    self.assertNotIn(json.loads((home / "device.json").read_text())["device"], output.getvalue())

    def test_actor_endpoint_ca_token_and_binding_each_gate_recovery(self):
        good = self.device(self.actor + "-device2")
        self.device(self.actor + "-other", actor="other-member")
        self.device(self.actor + "-url", url="https://127.0.0.1:8768")
        self.device(self.actor + "-ca", ca_hash=digest(b"other CA"))
        missing = self.device(self.actor + "-partial")
        (missing / "worker.token").unlink()
        wrong_post = self.device(self.actor + "-different-post")
        self.bind(wrong_post, post=str(uuid4()))
        replaced = self.device(self.actor + "-replaced")
        self.bind(replaced, device=secrets.token_urlsafe(32))
        found, _ = self.discover()
        self.assertEqual([d.home for d in found], [good])
        with closing(sqlite3.connect(wrong_post / "chat-window.sqlite")) as db:
            self.assertNotEqual(db.execute("SELECT post FROM binding").fetchone()[0], self.post)

    def test_linked_device_directory_is_never_adopted(self):
        foreign = self.device(self.base / "outside discovery")
        self.devices.mkdir(exist_ok=True)
        try:
            (self.devices / self.actor).symlink_to(foreign, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Directory symlinks unavailable on this account")
        discovered, _ = self.discover()
        self.assertEqual(discovered, [])

    def test_stable_selection_reuses_renewed_ticket_but_rejects_replaced_device(self):
        home = self.device(self.actor)
        chosen = self.discover()[0][0]
        saved = self.base / "selection.json"
        reconnect.selection(saved, chosen)
        (home / "worker.token").write_text(secrets.token_urlsafe(32), encoding="ascii")
        self.assertEqual(reconnect.restore_selection(saved, self.discover()[0]), chosen)
        self.device(self.actor)
        with self.assertRaises(ValueError):
            reconnect.restore_selection(saved, self.discover()[0])

    def test_native_handover_allows_original_window_to_receive_and_submit_once(self):
        home = self.device(self.actor + "-device2")
        session, task = str(uuid4()), str(uuid4())
        request = {"v": 1, "actor": self.actor, "thread": self.post, "task": task,
                   "stage": "direct", "prompt": "请读这条合成测试问题。",
                   "challenge": secrets.token_urlsafe(32),
                   "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}

        def in_window(operation, task_id=None, text=None):
            output = io.StringIO()
            with redirect_stdout(output):
                reconnect.handover(self.discover()[0][0], self.actor, self.post, operation, task_id, text)
            value = output.getvalue()
            for private in (request["challenge"], session, json.loads((home / "device.json").read_text())["device"]):
                self.assertNotIn(private, value)
            return json.loads(value)

        with patch.dict(os.environ, CODEX_THREAD_ID=session):
            with patch("desk.handoff_route.native_thread", return_value={"cwd": str(Path.cwd())}) as native:
                self.assertEqual(in_window("next")["requests"], [])
                native.assert_called_once()
            write_json(self.default_box / "requests" / (task + ".json"), request)
            self.assertEqual([q["prompt"] for q in in_window("next")["requests"]], [request["prompt"]])
            with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())):
                with self.assertRaises(ValueError):
                    in_window("next")
            answer = "这段正文由合成测试生成。"
            self.assertEqual(in_window("reply", task, answer)["status"], "submitted")
            self.assertEqual(in_window("reply", task, answer)["status"], "already-submitted")
            receipt = in_window("receipt", task)
            self.assertEqual((receipt["text"], receipt["thread"]), (answer, self.post))
            self.assertIsNone(receipt["relay_receipt"])

    def test_enable_inbox_restores_manual_pairing_and_wakes_only_the_original_chat_once(self):
        from desk import window_listener, windows_startup
        home = self.device(self.actor + "-device2")
        kit = self.base.parent / "Offline Kit"
        kit.mkdir()
        actor, post, session = self.actor, self.post, str(uuid4())
        for name in ("reconnect.py", "Take-Over.cmd", "Enable-Inbox.cmd"):
            (kit / name).write_bytes(b"offline launcher fixture")
        with zipfile.ZipFile(kit / "worker.zip", "w") as bundle:
            for src in (Path(__file__).resolve().parents[1] / "desk").glob("*.py"):
                bundle.write(src, "desk/" + src.name)
            bundle.writestr("ca.pem", b"fixture CA")
            bundle.writestr("endpoint.json", json.dumps({"url": self.url}))
        write_json(kit / "reconnect.json", {"actor": actor, "post": post, "peer": "other-peer",
                   "worker_sha256": digest((kit / "worker.zip").read_bytes())})
        args = SimpleNamespace(operation="enable-inbox", task=None, text=None)
        output = io.StringIO()
        with (patch.object(reconnect, "__file__", str(kit / "reconnect.py")),
              patch.object(reconnect.sys, "platform", "win32"), patch.object(reconnect.sys, "path", list(reconnect.sys.path)),
              patch.dict(os.environ, LOCALAPPDATA=str(self.base), CODEX_THREAD_ID=session),
              patch.object(windows_startup, "device_home", return_value=self.devices / actor),
              patch.object(windows_startup, "scheduler", return_value={"installed": True, "enabled": True,
                                                                       "state": "running"}) as scheduler,
              patch.object(window_listener, "native_thread", return_value={"cwd": str(Path.cwd())}),
              patch.object(reconnect, "connection_status"), redirect_stdout(output)):
            reconnect.run(args)
            self.assertTrue((self.base / "RelayDesk-Reconnect" / "selection.json").is_file())
            self.assertEqual(json.loads(self.startup.read_text())["home"], str(home))
            self.assertIn('"action": "event-wake"', output.getvalue())
            self.assertEqual(window_listener.control(home, actor, "status")["action"], "event-wake")
            calls = scheduler.call_count
            with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())), self.assertRaises(ValueError):
                reconnect.run(args)
            self.assertEqual(scheduler.call_count, calls)
            tid = str(uuid4())
            request = {"v": 1, "actor": actor, "thread": post, "task": tid, "stage": "direct",
                       "prompt": "合成来件", "challenge": secrets.token_urlsafe(32),
                       "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}
            write_json(self.default_box / "requests" / (tid + ".json"), request)
            native_queue = Mock(return_value="queued")
            self.assertEqual(window_listener.notify_once(actor, home, self.default_box, dispatch=native_queue), "queued")
            reconnect.run(args)
            self.assertEqual(window_listener.notify_once(actor, home, self.default_box, dispatch=native_queue), "idle")
            native_queue.assert_called_once_with(Path.cwd(), session, tid, kind="mailbox", post=post, actor=actor)
            scheduler.side_effect = PermissionError("Task Scheduler is unavailable")
            with patch.object(windows_startup, "run_with_listener") as foreground:
                reconnect.run(args)
            self.assertEqual(foreground.call_count, 1)
            self.assertEqual(foreground.call_args.args[:2], (actor, home))
            self.assertEqual(window_listener.control(home, actor, "status")["action"], "event-wake")
            self.assertIn(tid, output.getvalue())
            self.assertNotIn(session, output.getvalue())
            self.assertNotIn(request["challenge"], output.getvalue())
            self.assertFalse(list((self.default_box / "replies").glob("*.json")))

    def test_enable_refuses_other_devices_receipt_runtime_without_registering(self):
        home = self.device(self.actor)
        selected = self.discover()[0][0]
        pyz = self.startup.parent / ("a" * 64) / "worker.pyz"
        pyz.parent.mkdir(parents=True)
        pyz.touch()
        write_json(self.startup, {"home": str(home), "mailbox": str(self.base / "another mailbox"),
                                  "runtime": str(pyz)})
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())), self.assertRaises(ValueError):
            reconnect.enable_inbox(selected, self.actor, self.post, self.startup, self.base / "kit")
        self.assertFalse((home / "chat-window.sqlite").exists())

    def test_repeated_setup_does_not_replace_a_running_unchanged_cmd(self):
        script = self.base / "Enable-Inbox.cmd"
        script.parent.mkdir(parents=True)
        script.write_bytes(b"running command script")
        with patch.object(reconnect.os, "replace", side_effect=PermissionError("open Windows script")):
            reconnect.stable_write(script, script.read_bytes())


class ReconnectArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bundle = self.root / "worker.zip"
        self.output = self.root / "runtime"
        self.output.mkdir(mode=0o700)
        self.public_files = {"desk/" + path.name: path.read_bytes() for path in
                             (Path(__file__).resolve().parents[1] / "desk").glob("*.py")}
        self.public_files.update({"ca.pem": b"fixture public CA",
                                  "endpoint.json": b'{"url":"https://127.0.0.1:8767"}'})

    def worker(self, extras=None):
        # Extra public documentation normally shipped in the owner-verified archive
        # is unnecessary for this launcher's runtime and should not be installed.
        with zipfile.ZipFile(self.bundle, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for name, data in (self.public_files | {"docs/example.md": b"public"} | (extras or {})).items():
                z.writestr(name, data)
        return digest(self.bundle.read_bytes())

    def test_approved_bytes_stage_only_runtime_and_public_connection_metadata(self):
        approved = self.worker()
        reconnect.verified_package(self.bundle, approved, self.output)
        staged = {p.relative_to(self.output).as_posix(): p.read_bytes()
                  for p in self.output.rglob("*") if p.is_file()}
        self.assertEqual(staged, self.public_files)

    def test_tamper_is_rejected_before_any_extraction(self):
        approved = self.worker()
        with self.bundle.open("ab") as f:
            f.write(b"modification")
        with self.assertRaises(ValueError):
            reconnect.verified_package(self.bundle, approved, self.output)
        self.assertFalse(list(self.output.iterdir()))

    def test_member_names_cannot_write_outside_runtime(self):
        for bad_name in ("../escaped.py", "desk/../../escaped.py", "desk/..\\..\\escaped.py"):
            with self.subTest(name=bad_name):
                approved = self.worker({bad_name: b"foreign"})
                try:
                    reconnect.verified_package(self.bundle, approved, self.output)
                except ValueError:
                    # Rejecting the complete package and allow-listing safe paths
                    # are both acceptable as long as this member is never written.
                    pass
                self.assertFalse((self.root / "escaped.py").exists())
                self.assertFalse(any("escaped" in p.name for p in self.output.rglob("*")))


@unittest.skipUnless(os.name == "posix", "Local owner issues the isolated TLS fixture's certificate on Linux")
class ReconnectOriginalDialogTests(unittest.TestCase):
    def test_bound_window_asks_once_and_reads_the_other_devices_signed_in_answer(self):
        from desk import chat_window
        from desk.cloud_actor import Mailbox
        from desk.cloud_worker import mailbox_step, prepare_mailbox
        from desk.pair_client import connect, self_check
        from desk.worker import Client, RemoteError
        from tests.test_peer_dialog import PeerDialogTests

        fixture = PeerDialogTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        actor, peer, post = fixture.lead, fixture.peer, fixture.thread
        device_home = fixture.home(actor)
        box = prepare_mailbox(fixture.root / "original-window-inbox", actor)
        url = json.loads((fixture.install / "endpoint.json").read_text())["url"]
        ca = digest((fixture.install / "ca.pem").read_bytes())

        def device():
            return reconnect.device_at(device_home, default_box=box, fixed_box=None, actor=actor,
                                       url=url, ca_hash=ca, post=post)

        def exchange(operation, *, task=None, text=None):
            return reconnect.dialog_action(device(), actor, post, peer, fixture.install, operation, task=task, text=text)

        # Initialize the recipient through its own device ticket and mailbox, so the
        # server can subsequently route this original window's question to it.
        receiver, grant = fixture.pair(peer)
        mailbox_step(receiver, grant, self_check(receiver, grant), fixture.home(peer), fixture.box)
        question = "第一行提问。\n第二行保留符号 & 引号。"
        answer = "  这是模拟对端交回的原文。\r\n第二段。  "
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())):
            with patch.object(Client, "call") as network, self.assertRaises(ValueError):
                exchange("ask-dot", text=question)
            network.assert_not_called()
            chat_window.main(["--actor", actor, "--home", str(device_home), "--mailbox", str(box),
                              "bind", "--post", post])
            with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())), patch.object(Client, "call") as network:
                with self.assertRaises(ValueError):
                    exchange("ask-dot", text=question)
                network.assert_not_called()

            second = fixture.owner.call("/api/threads", {"key": "second", "scope": "demo", "title": "另一个原帖"})["id"]
            other_dialog = fixture.allow(second)
            dispatched = exchange("ask-dot", text=question)
            task = dispatched["task"]
            self.assertEqual(exchange("ask-dot", text=question)["task"], task)
            self.assertIsNone(exchange("read-dot", task=task)["answer"])
            self.assertTrue(receiver.call("/api/pair/next", {})["changed"])
            receiver, grant = connect(fixture.install, fixture.home(peer), None, peer)
            mailbox_step(receiver, grant, self_check(receiver, grant), fixture.home(peer), fixture.box)
            mailbox = Mailbox(fixture.box, peer)
            request, = mailbox.pending()
            self.assertEqual((request["task"], request["thread"]), (task, post))
            mailbox.reply(task, request["challenge"], answer)
            mailbox_step(receiver, grant, self_check(receiver, grant), fixture.home(peer), fixture.box)
            read = exchange("read-dot", task=task)
            self.assertEqual((read["question"], read["answer"], read["status"]), (question, answer, "succeeded"))
            confirmed = fixture.owner.call(fixture.post)
            authored = [(m["actor"], m["text"], m["id"]) for m in confirmed["messages"]
                        if m["kind"] in {"dispatch", "succeeded"} and m["task_id"] == task]
            self.assertEqual([(a, t) for a, t, _ in authored], [(actor, question), (peer, answer)])
            self.assertEqual(authored[-1][-1], read["receipt"])
            self.assertEqual(len(confirmed["tasks"]), 1)
            self.assertEqual(fixture.owner.call("/api/threads/" + second)["tasks"], [])
            foreign = fixture.cli("ask", "--dialog", other_dialog, "--text", "另一张帖的问题")["task"]
            with self.assertRaises((ValueError, RemoteError)):
                exchange("read-dot", task=foreign)
            for private in (request["challenge"], os.environ["CODEX_THREAD_ID"],
                            (device_home / "worker.token").read_text().strip()):
                self.assertNotIn(private, json.dumps([dispatched, read]))


if __name__ == "__main__":
    unittest.main()
