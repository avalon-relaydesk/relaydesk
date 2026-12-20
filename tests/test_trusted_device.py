from contextlib import closing, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import secrets
import tempfile
import time
import unittest
from unittest.mock import patch

from desk import trusted_device
from desk.device_link import approve
from desk.pair_registry import ACCESS_SECONDS, Registry, UNTIL_REVOKED, digest
from desk.persona import paired_card
from desk.store import Fault


class TrustedDeviceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        directory = self.state / "pairing"
        directory.mkdir()
        self.registry = Registry(directory)

    def pair(self, actor, follow=0):
        code = self.registry.issue(actor, "demo", "thread", "task", follow)
        credentials = {"device": secrets.token_urlsafe(32), "access": secrets.token_urlsafe(32)}
        self.registry.exchange(credentials | {"code": code}, first=True)
        return credentials

    def enable(self, seen):
        return trusted_device.enable(self.state, seen["actor"], expected_revision=seen["revision"],
                                     expected_fingerprint=seen["fingerprint"])

    def test_exact_device_only_past_old_deadline_work_tickets_remain_short_and_revocable(self):
        keys = self.pair("primary")
        self.pair("secondary")
        second = trusted_device.status(self.state, "secondary")
        old = trusted_device.status(self.state, "primary")
        self.assertEqual(old["fingerprint"], "rd1-" + digest(keys["device"]))
        grant = self.registry.bound(keys["access"])
        with self.assertRaisesRegex(Fault, "变更"):
            self.enable(old | {"fingerprint": second["fingerprint"]})
        current = self.enable(old)
        self.assertEqual(current["device_until"], UNTIL_REVOKED)
        self.assertNotEqual(current["revision"], old["revision"])
        self.assertEqual(self.enable(current), current)
        self.assertEqual(second, trusted_device.status(self.state, "secondary"))
        trusted = self.registry.bound(keys["access"])
        for field in ("admission", "follow_after", "scope", "thread", "task", "access_until"):
            self.assertEqual(trusted[field], grant[field])
        self.assertIsNone(paired_card(self.registry, trusted, "GET", {})["authorization"]["expiresAt"])
        with closing(trusted_device.registry_connection(self.state, "ro")) as db:
            events = db.execute("SELECT count(*) FROM audit WHERE operation='trust-until-revoked'").fetchone()[0]
            self.assertEqual(events, 1)
        later = old["device_until"] + 86400
        with patch("time.time", return_value=later):
            self.assertEqual(self.registry.exchange(keys, first=False)["access_until"], later + ACCESS_SECONDS)
            self.assertEqual(trusted_device.status(self.state, "secondary")["status"], "expired")
            with self.assertRaises(Fault):
                self.registry.revoke("primary", expected=old["revision"])
            self.registry.revoke("primary", expected=current["revision"])
            with self.assertRaises(Fault):
                self.registry.exchange(keys, first=False)

    def test_replacement_during_confirmation_cannot_be_extended(self):
        self.pair("primary")
        def replace_then_confirm(_):
            self.registry.revoke("primary")
            self.pair("primary")
            return "primary"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), patch("builtins.input", side_effect=replace_then_confirm):
            with self.assertRaises(SystemExit) as stale:
                trusted_device.main(["enable", "--actor", "primary", "--state", str(self.state)])
        self.assertEqual(stale.exception.code, 2)
        self.assertEqual(trusted_device.status(self.state, "primary")["status"], "eligible")

    def test_reject_pending_restricted_unclaimed_and_expired(self):
        self.registry.issue("waiting", "demo", "thread", "task", 0)
        with self.assertRaises(Fault):
            self.enable(trusted_device.status(self.state, "waiting"))
        unused = secrets.token_urlsafe(32)
        approve(self.state, "waiting", "rd1-" + digest(unused))
        waiting = trusted_device.status(self.state, "waiting")
        self.assertEqual(waiting["status"], "unpaired")
        with self.assertRaises(Fault):
            self.enable(waiting)
        self.pair("single", follow=None)
        self.pair("external")
        self.pair("mandated")
        self.pair("late")
        with self.registry.transaction() as db:
            db.execute("UPDATE grants SET external_task_only=1 WHERE actor='external'")
            db.execute("UPDATE grants SET mandate_id='existing-mandate' WHERE actor='mandated'")
            db.execute("UPDATE grants SET device_until=? WHERE actor='late'", (time.time() - 1,))
        for actor in ("single", "external", "mandated", "late"):
            with self.subTest(actor=actor), self.assertRaises(Fault):
                self.enable(trusted_device.status(self.state, actor))


if __name__ == "__main__":
    unittest.main()
