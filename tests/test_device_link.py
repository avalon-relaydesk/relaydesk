from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
import io

from desk.device_link import approve
from desk.invitation import grant_row
from desk.pair import PairRelay, configure, issue
from desk.pair_registry import Registry, digest, registered
from desk.store import Fault
from desk.worker_download import CURRENT, PATH, SELECTION_FILE, bootstrap, publish, set_current


@unittest.skipIf(os.name == "nt", "POSIX fcntl relay enrollment fixture runs on Linux")
class DeviceLinkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"
        with socket.socket() as pick:
            pick.bind(("127.0.0.1", 0))
            self.port = pick.getsockname()[1]
        configure(self.state, "127.0.0.1", "127.0.0.1/32", self.port)
        self.registry = Registry(self.state / "pairing")
        self.checksum = publish(self.state)
        self.relay = PairRelay(self.state)
        server = threading.Thread(target=self.relay.serve_forever, daemon=True)
        server.start()
        self.addCleanup(self.relay.server_close)
        self.addCleanup(self.relay.shutdown)

    def get(self, path, context=None):
        tls = context or ssl.create_default_context(cafile=self.state / "pairing/pickup/ca.pem")
        with closing(http.client.HTTPSConnection("127.0.0.1", self.port, context=tls, timeout=4)) as wire:
            wire.request("GET", path)
            res = wire.getresponse()
            return res.status, res.read()

    def test_download_only_published_bytes_checks_path_digest_and_tls(self):
        path = PATH + self.checksum + ".zip"
        status, body = self.get(path)
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(body).hexdigest(), self.checksum)
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            self.assertIn("desk/device_link.py", z.namelist())
            self.assertFalse(any("invite.json" in p or ".key" in p or ".sqlite" in p or
                                 p.startswith(".relay") for p in z.namelist()))
        for name in ["../invitations/secret.json", "../server.key", "%2E%2E/registry.sqlite", "x"*64+".zip"]:
            self.assertEqual(self.get(PATH + name)[0], 404)
        self.assertEqual(self.get("/api/pair/invitations/my.json")[0], 401)
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.get(path, ssl.create_default_context())
        blob = self.state / "pairing/public-workers" / (self.checksum + ".zip")
        blob.write_bytes(b"changed")
        self.assertEqual(self.get(path)[0], 409)
        blob.unlink()
        blob.symlink_to(self.state / "pairing/server.key")
        self.assertEqual(self.get(path)[0], 404)

    def test_current_manifest_is_owner_selected_and_preserves_older_digest_urls(self):
        self.assertEqual(self.get(CURRENT)[0], 404)
        cli = subprocess.run([sys.executable, "-m", "desk.worker_download", "--state", str(self.state),
                              "--set-current", "--sha256", self.checksum], check=True,
                             text=True, capture_output=True)
        first = {"sha256": self.checksum, "path": PATH + self.checksum + ".zip"}
        self.assertEqual(json.loads(cli.stdout), first)
        self.assertEqual(json.loads(self.get(CURRENT)[1]), first)
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.get(CURRENT, ssl.create_default_context())
        ca = self.state / "pairing/pickup/ca.pem"
        ca.write_bytes(ca.read_bytes() + b"\n")
        newer = publish(self.state)
        self.assertNotEqual(newer, self.checksum)
        self.assertEqual(json.loads(self.get(CURRENT)[1]), first)
        for invalid in ("0" * 64, "https://example.org/update", "../invitations/private"):
            with self.assertRaises(Fault):
                set_current(self.state, invalid)
        self.assertEqual(json.loads(self.get(CURRENT)[1]), first)
        set_current(self.state, newer)
        self.assertEqual(json.loads(self.get(CURRENT)[1]), {"sha256": newer, "path": PATH + newer + ".zip"})
        self.assertEqual(hashlib.sha256(self.get(first["path"])[1]).hexdigest(), self.checksum)

    def test_current_manifest_refuses_tampered_archive_or_invalid_selection(self):
        set_current(self.state, self.checksum)
        folder = self.state / "pairing"
        marker = folder / SELECTION_FILE
        marker.write_bytes(b"https://example.org/update.zip\n")
        self.assertEqual(self.get(CURRENT)[0], 409)
        marker.unlink()
        marker.symlink_to(folder / "server.key")
        self.assertEqual(self.get(CURRENT)[0], 409)
        set_current(self.state, self.checksum)
        self.assertFalse(marker.is_symlink())
        archive = folder / "public-workers" / (self.checksum + ".zip")
        archive.write_bytes(b"modified archive")
        self.assertEqual(self.get(CURRENT)[0], 409)
        archive.unlink()
        self.assertEqual(self.get(CURRENT)[0], 404)

    def test_bootstrap_download_then_approve_and_real_https_renew(self):
        code = issue(self.state, "codex-peer", follow_owner=True)
        # Existing issued member, original one-time code expired before download.
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            db.execute("UPDATE grants SET code_until=0 WHERE actor='codex-peer'")
        powershell = bootstrap(self.state, self.checksum, "codex-peer")
        self.assertNotIn(code, powershell)
        self.assertNotIn("unverified", powershell)
        script = powershell.split("$relayDir = @'\n", 1)[1].split("\n'@ | py -3 -I -", 1)[0]
        ready = subprocess.run([sys.executable, "-I", "-"], cwd=self.root, input=script, text=True,
                               capture_output=True, timeout=15, check=True)
        package = self.root / ready.stdout.strip()
        self.assertTrue((package / "desk/device_link.py").is_file())
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / "data"), LOCALAPPDATA=str(self.root / "data"),
                   XDG_STATE_HOME=str(self.root / "locks"), PYTHONUTF8="1")
        # Real CLI starts before the owner knows the new fingerprint.
        cmd = [sys.executable, "-m", "desk.device_link", "join", "--actor", "codex-peer", "--once", "--wait", "25"]
        out = self.root / "device-out.txt"
        with out.open("w", encoding="utf-8") as stream, subprocess.Popen(cmd, cwd=package, env=env, stdout=stream,
                                                   stderr=subprocess.PIPE, text=True, encoding="utf-8") as child:
            try:
                until = time.monotonic() + 6
                while not out.stat().st_size and child.poll() is None and time.monotonic() < until:
                    time.sleep(.05)
                line = out.read_text(encoding="utf-8").strip()
                self.assertRegex(line, r"^codex-peer public device fingerprint: rd1-[0-9a-f]{64}$")
                fingerprint = line.rsplit(" ", 1)[1]
                self.assertIsNone(grant_row(self.state, "codex-peer")["device_hash"])
                approve(self.state, "codex-peer", fingerprint)
                approve(self.state, "codex-peer", fingerprint)
                _, errors = child.communicate(timeout=12)
                self.assertEqual(child.returncode, 0, errors)
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=5)
        local = self.root / "data/RelayDesk/codex-peer"
        private = json.loads((local / "device.json").read_text())["device"]
        self.assertNotIn(private, out.read_text())
        self.assertNotIn((local / "worker.token").read_text().strip(), out.read_text())
        row = grant_row(self.state, "codex-peer")
        self.assertEqual(row["device_hash"], digest(private))
        self.assertEqual(registered(self.state / "pairing")["codex-peer"]["pairing_status"], "paired")
        self.assertIsNone(row["code_hash"])
        self.assertIsNotNone(row["access_hash"])
        with self.assertRaises(Fault):
            self.registry.exchange({"expected_actor":"codex-peer", "device":fingerprint[4:],
                                    "access":secrets.token_urlsafe(32)}, first=False)
        with self.assertRaises(Fault):
            self.registry.exchange({"expected_actor":"codex-peer", "device":secrets.token_urlsafe(32),
                                    "access":secrets.token_urlsafe(32), "code":code}, first=True)
        self.assertTrue((self.root / "data/RelayDesk-mailboxes/codex-peer/requests").is_dir())

    def test_owner_cannot_rebind_revoked_expired_or_occupied_members(self):
        fingerprint = "rd1-" + digest(secrets.token_urlsafe(32))
        issue(self.state, "first")
        approve(self.state, "first", fingerprint)
        self.assertEqual(registered(self.state / "pairing")["first"]["pairing_status"], "pending")
        issue(self.state, "second")
        with self.assertRaises(Fault):
            approve(self.state, "second", fingerprint)
        other = "rd1-" + digest(secrets.token_urlsafe(32))
        with self.assertRaises(Fault):
            approve(self.state, "first", other)
        issue(self.state, "third")
        self.registry.revoke("third")
        for actor in ["third", "unknown"]:
            with self.assertRaises(Fault):
                approve(self.state, actor, other)
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            db.execute("UPDATE grants SET device_until=0 WHERE actor='second'")
        with self.assertRaises(Fault):
            approve(self.state, "second", other)
        with self.assertRaises(ValueError):
            approve(self.state, "first", other[:12])
