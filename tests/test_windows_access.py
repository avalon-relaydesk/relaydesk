"""Owner login surface and confirmation replay against the local HTTP handler."""
from hashlib import sha256
import json
from pathlib import Path
import secrets
import tempfile
from threading import Thread
import unittest
from uuid import uuid4

from desk import trusted_device, windows_package
from desk.admin import init
from desk.pair_registry import Registry
from desk.server import Relay
from desk.worker import Client, RemoteError


class WindowsAccessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = init(Path(tmp.name), seed_demo=True)
        self.actor = "lab-windows"
        self.path = "/api/windows-receivers/" + self.actor
        self.pairing = self.state / "pairing"
        self.folder = self.pairing / "windows-receivers"
        self.folder.mkdir(parents=True)
        self.registry = Registry(self.pairing)
        self.post = str(uuid4())
        self.pair()
        relay = Relay(("127.0.0.1", 0), self.state)
        self.addCleanup(relay.server_close)
        worker = Thread(target=relay.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(relay.shutdown)
        self.url = f"http://127.0.0.1:{relay.server_port}"
        self.owner = Client(self.url, (self.state / "tokens/owner").read_text().strip())
        self.other = Client(self.url, (self.state / "tokens/backend").read_text().strip())

    def pair(self):
        code = self.registry.issue(self.actor, "demo", self.post, "task", 0)
        self.registry.exchange({"device": secrets.token_urlsafe(32), "access": secrets.token_urlsafe(32), "code": code}, True)

    def manifest(self):
        _, binding = windows_package.device_binding(self.state, self.actor)
        endpoint = "https://127.0.0.1:8767"
        (self.pairing / "endpoint.json").write_text(json.dumps({"url": endpoint}))
        archive = b"synthetic release for the owner view"
        checksum = sha256(archive).hexdigest()
        (self.folder / (checksum + ".zip")).write_bytes(archive)
        (self.folder / (self.actor + ".json")).write_text(json.dumps({
            "binding": binding, "endpoint": endpoint, "post": self.post, "sha256": checksum,
            "pin": "sha256//" + "B" * 43 + "="}))

    def advertised(self, client):
        return any(m.get("windows_receiver") for m in client.call("/api/me")["members"] if m["id"] == self.actor)

    def test_owner_install_instructions_and_exact_repeat_after_lost_response(self):
        self.manifest()
        self.assertTrue(self.advertised(self.owner))
        self.assertFalse(self.advertised(self.other))
        before = self.owner.call(self.path)
        self.assertIn(before["url"], before["windows_instruction"])
        self.assertIn(before["sha256"], before["url"])
        self.assertEqual((before["scope"], before["post"], before["status"]), ("demo", self.post, "eligible"))
        review = {k: before[k] for k in ("revision", "fingerprint")}
        after = self.owner.call(self.path, review)
        self.assertEqual(after["status"], "trusted")
        self.assertEqual(self.owner.call(self.path, review), after)
        self.assertEqual(self.owner.call(self.path), after)
        with self.registry.transaction() as db:
            count, = db.execute("SELECT COUNT(*) FROM audit WHERE operation='trust-until-revoked'").fetchone()
            self.assertEqual(count, 1)

    def test_absent_release_nonowner_and_stale_manifest_fence(self):
        for client, code in [(self.owner, 404), (self.other, 403), (Client(self.url, ""), 401)]:
            for data in (None, {}):
                with self.assertRaises(RemoteError) as denied:
                    client.call(self.path, data)
                self.assertEqual(denied.exception.status, code)
        self.assertFalse(self.advertised(self.owner))
        self.manifest()
        before = self.owner.call(self.path)
        review = {k: before[k] for k in ("revision", "fingerprint")}
        with self.assertRaises(RemoteError) as forged:
            self.other.call(self.path, review)
        self.assertEqual(forged.exception.status, 403)
        self.registry.revoke(self.actor)
        self.pair()
        with self.assertRaises(RemoteError) as expired_manifest:
            self.owner.call(self.path, review)
        self.assertEqual(expired_manifest.exception.status, 404)
        self.manifest()
        with self.assertRaises(RemoteError) as stale:
            self.owner.call(self.path, review)
        self.assertEqual(stale.exception.status, 409)
        self.assertEqual(trusted_device.status(self.state, self.actor)["status"], "eligible")
