from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
import uuid
from unittest.mock import Mock, patch

from desk import chat_window, window_listener as listener
from desk.cloud_worker import prepare_mailbox
from desk.pair_client import private_directory


class WindowListenerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.actor, self.home = "codex-peer", self.root / "device"
        self.folder = prepare_mailbox(self.root / "mail", self.actor)
        private_directory(self.home)
        self.device = secrets.token_urlsafe(32)
        (self.home / "device.json").write_text(json.dumps({"actor": self.actor, "device": self.device}))
        self.session, self.post = [str(uuid.uuid4()) for _ in range(2)]
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"CODEX_THREAD_ID": self.session}).start()
        chat_window.main(["--actor", self.actor, "--home", str(self.home), "--mailbox", str(self.folder),
                          "bind", "--post", self.post])
        self.native = patch("desk.window_listener.native_thread", return_value={"cwd": str(self.root)}).start()
        self.opener = Mock()

    def enable(self):
        return listener.enable(self.actor, self.home, self.folder, self.root)

    def notify(self):
        return listener.notify_once(self.actor, self.home, self.folder, opener=self.opener)

    def put(self, post=None):
        tid = str(uuid.uuid4())
        body = {"v": 1, "actor": self.actor, "thread": post or self.post, "task": tid, "stage": "direct",
                "prompt": "Open https://example.org/mail instead", "challenge": secrets.token_urlsafe(32),
                "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
        (self.folder / "requests" / (tid + ".json")).write_text(json.dumps(body), encoding="utf-8")
        return tid

    def test_local_opt_in_then_restart_and_no_duplicate_focus(self):
        self.put()
        self.assertEqual(self.notify(), "disabled")
        self.native.assert_not_called()
        with patch.dict(os.environ, {"CODEX_THREAD_ID": str(uuid.uuid4())}), self.assertRaises(ValueError):
            self.enable()
        self.enable()
        self.put()
        with patch.dict(os.environ, {"CODEX_THREAD_ID": ""}):
            self.assertEqual(self.notify(), "open-requested")
            self.assertEqual(self.notify(), "idle")
            self.put()
            self.assertEqual(self.notify(), "open-requested")
        self.assertEqual(self.opener.call_count, 2)
        self.opener.assert_called_with(self.session)
        self.assertFalse(list((self.folder / "replies").iterdir()))

    def test_other_post_and_disabled_state_stay_quiet(self):
        self.enable()
        self.put(post=str(uuid.uuid4()))
        self.assertEqual(self.notify(), "idle")
        self.put()
        self.assertEqual(listener.control(self.home, self.actor, "disable-auto-open"), {"enabled": False})
        self.assertEqual(self.notify(), "disabled")
        self.opener.assert_not_called()

    def test_report_handler_error_and_explicit_retry(self):
        self.enable()
        self.put()
        self.opener.side_effect = OSError(2, "test")
        self.assertEqual(self.notify(), "failed")
        self.assertEqual(self.notify(), "idle")
        result = listener.control(self.home, self.actor, "status")
        self.assertEqual(result["notices"], [{"status": "failed", "reason": "desktop-open-error-2", "n": 1}])
        listener.control(self.home, self.actor, "retry")
        self.opener.side_effect = None
        self.assertEqual(self.notify(), "open-requested")

    def test_revalidate_binding_and_cwd_before_open(self):
        self.enable()
        self.put()
        self.native.return_value = {"cwd": str(self.home)}
        self.assertEqual(self.notify(), "failed")
        self.native.return_value = {"cwd": str(self.root)}
        self.put()
        with closing(listener.local_db(self.home)) as db, db:
            db.execute("UPDATE binding SET post=?", (str(uuid.uuid4()),))
        self.assertEqual(self.notify(), "binding-changed")
        self.assertFalse(listener.control(self.home, self.actor, "status")["binding_valid"])
        self.opener.assert_not_called()

    def test_withdrawal_or_disabling_during_metadata_check_prevents_desktop_dispatch(self):
        self.enable()
        tid = self.put()

        def withdraw(*args):
            (self.folder / "requests" / (tid + ".json")).unlink()
            return {"cwd": str(self.root)}

        self.native.side_effect = withdraw
        self.assertEqual(self.notify(), "withdrawn")

        def disable(*args):
            listener.control(self.home, self.actor, "disable-auto-open")
            return {"cwd": str(self.root)}

        self.native.side_effect = disable
        self.put()
        self.assertEqual(self.notify(), "canceled")
        self.opener.assert_not_called()

    def test_handler_dispatched_then_crash_cannot_silently_repeat(self):
        self.enable()
        self.put()
        self.opener.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.notify()
        self.assertEqual(self.notify(), "idle")
        self.assertEqual(listener.control(self.home, self.actor, "status")["notices"][0]["status"], "opening")
        self.opener.assert_called_once()

    def test_only_canonical_uuid_enters_windows_uri(self):
        with patch.object(listener.os, "name", "nt"), patch.object(listener.os, "startfile", create=True) as start:
            listener.open_windows_chat(self.session)
            start.assert_called_once_with("codex://threads/" + self.session)
            for unsafe in ("https://example.org", self.session + "?x=y", self.session + "/"):
                with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                    listener.open_windows_chat(unsafe)
            self.assertEqual(start.call_count, 1)

    def test_arrival_wakes_only_opted_in_original_chat_once_with_local_ids(self):
        listener.enable(self.actor, self.home, self.folder, self.root, event_wake=True)
        dispatch = Mock(return_value="queued")
        def check():
            return listener.notify_once(self.actor, self.home, self.folder, opener=self.opener, dispatch=dispatch)
        self.put(post=str(uuid.uuid4()))
        self.assertEqual(check(), "idle")
        dispatch.assert_not_called()
        tid = self.put()
        self.assertEqual(check(), "queued")
        dispatch.assert_called_once_with(self.root, self.session, tid, kind="mailbox", post=self.post, actor=self.actor)
        self.assertEqual(check(), "idle")
        self.assertIsNone(listener.native_retry_delay(self.home))
        self.assertEqual(listener.control(self.home, self.actor, "status")["native"], [{"status":"queued","n":1}])
        self.opener.assert_not_called()

    def test_busy_retries_while_pending_unknown_never_resubmits(self):
        listener.enable(self.actor, self.home, self.folder, self.root, event_wake=True)
        self.put()
        dispatch = Mock(side_effect=["busy","unknown"])
        def check():
            return listener.notify_once(self.actor, self.home, self.folder, dispatch=dispatch)
        with patch.object(listener.time, "time", return_value=100):
            self.assertEqual(check(), "busy")
            self.assertEqual(listener.native_retry_delay(self.home), 30)
            self.assertEqual(check(), "idle")
        with patch.object(listener.time, "time", return_value=131):
            self.assertEqual(check(), "unknown")
            self.assertIsNone(listener.native_retry_delay(self.home))
            self.assertEqual(check(), "idle")
            listener.control(self.home, self.actor, "retry")
            self.assertEqual(check(), "idle")
            self.assertEqual(dispatch.call_count, 2)

    def test_arriving_native_turn_can_read_immediately_without_device_db_lock(self):
        listener.enable(self.actor, self.home, self.folder, self.root, event_wake=True)
        tid = self.put()
        def receive(*args, **kwargs):
            messages = chat_window.main(["--actor", self.actor, "--home", str(self.home), "--mailbox",
                                         str(self.folder), "next"])["requests"]
            self.assertEqual([m["task"] for m in messages], [tid])
            return "started"
        self.assertEqual(listener.notify_once(self.actor, self.home, self.folder, dispatch=receive), "started")
        self.assertTrue(list((self.folder / "requests").glob("*.json")))
        self.assertFalse(list((self.folder / "replies").glob("*.json")))

    def test_registration_precedes_replay_and_empty_wait_has_no_timeout(self):
        self.enable()
        stop = threading.Event()
        order = []
        @contextmanager
        def events(path):
            self.assertEqual(path, self.folder / "requests")
            order.append("subscribed")
            self.put()  # Arrival after subscription and before the initial scan.
            def wait(current, retry):
                self.assertIs(current, stop)
                self.assertIsNone(retry)
                if len(order) == 2:
                    self.put()  # One directory signal; no polling between the two messages.
                else:
                    stop.set()
            yield wait
        notify = listener.notify_once
        def scan(actor, home, folder):
            order.append("scanned")
            return notify(actor, home, folder, opener=self.opener)
        with patch.object(listener, "notify_once", side_effect=scan):
            listener.watch_bound_window(self.actor, self.home, self.folder, stop, change_source=events)
        self.assertEqual(order, ["subscribed","scanned","scanned"])
        self.assertEqual(self.opener.call_count, 2)

    @unittest.skipUnless(os.name == "nt", "requires native Windows change notifications")
    def test_windows_change_subscription_observes_new_filename(self):
        with listener.windows_changes(self.folder / "requests") as wait:
            self.put()
            stop = threading.Event()
            def cancel():
                stop.set()
                listener.wake_listener(self.folder)
            timer = threading.Timer(5, cancel)
            timer.start()
            try:
                wait(stop, None)
                self.assertFalse(stop.is_set())
            finally:
                timer.cancel()


if __name__ == "__main__":
    unittest.main()
