"""The backup companion only sees synthetic accounts in this test suite."""
from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import avalon_backup as backup


class ProfileBackups(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name)
        self.state = home / "data"
        self.archives = home / "backup"
        self.archives.mkdir()
        (self.state / "tokens").mkdir(parents=True)
        (self.state / "tokens" / "owner").write_bytes(b"synthetic-profile-fixture")
        self.note = self.state / "交接清单.md"
        self.note.write_text("测试资料", encoding="utf-8")
        self.db = sqlite3.connect(self.state / "central.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA wal_autocheckpoint=0")
        self.db.execute("CREATE TABLE activity(name text)")
        self.add("before")

    def add(self, name):
        with self.db:
            self.db.execute("INSERT INTO activity VALUES(?)", (name,))

    def rows(self, path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
            return con.execute("SELECT * FROM activity").fetchall()

    def test_unsafe_windows_archive_names_are_rejected(self):
        for name in ("", ".", "..", "../x", "a/../b", "a/./b", "a//b", "a/", "/b",
                     "C:/x", "\\\\host\\file", "x:stream", "a./b", "a /b", "dir/<file>",
                     "nul", "LPT3.txt", "com1", "CON", "a\\b", "ok/\x00"):
            with self.subTest(name=name), self.assertRaises(backup.BackupError):
                backup.safe_name(name)
        self.assertEqual(backup.safe_name("目录/文档.txt"), ("目录", "文档.txt"))
        for name in ("../../odd", "av-..", "", "example.avprofile", "av-20261219T125501Z-../../evil"):
            with self.assertRaises(backup.BackupError):
                backup.open_backup(self.archives, name)

    @unittest.skipUnless(hasattr(sqlite3.Connection, "serialize"), "SQLite serialization required")
    def test_wal_snapshot_includes_commits_and_preserves_later_activity(self):
        (self.state / "activity-wal").write_bytes(b"unrelated")
        with closing(sqlite3.connect(self.state / "central.sqlite")) as writer:
            writer.execute("INSERT INTO activity VALUES('uncommitted')")
            archive = backup.package(self.state)
            writer.rollback()
        self.add("after")
        self.note.write_text("新版", encoding="utf-8")
        target = self.archives / "alone"
        target.mkdir()
        self.assertEqual(backup.validate(archive, target)[:2], (4, 1))
        self.assertEqual(self.rows(target / "central.sqlite"), [("before",)])
        self.assertFalse((target / "central.sqlite-wal").exists())
        self.assertFalse((target / "central.sqlite-shm").exists())
        self.assertEqual((target / "activity-wal").read_bytes(), b"unrelated")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM activity").fetchone()[0], 2)
        self.assertEqual((target / self.note.name).read_text(encoding="utf-8"), "测试资料")
        self.assertEqual(self.note.read_text(encoding="utf-8"), "新版")
        with self.assertRaises(backup.BackupError):
            backup.validate(archive, target)

    def test_no_follow_hardlinks_and_refuse_oversize(self):
        external = self.archives / "unrelated"
        external.write_bytes(b"do not change")
        (self.state / "link").hardlink_to(external)
        with self.assertRaises(backup.BackupError):
            backup.inventory(self.state, live=True)
        self.assertEqual(external.read_bytes(), b"do not change")
        with self.assertRaises(backup.BackupError):
            backup.checked_bytes(self.note, 1)

    def test_redirected_database_sidecars_cannot_escape_inventory(self):
        other = self.archives / "other"
        other.write_bytes(b"unrelated sentinel")
        copy = self.state / "second.sqlite"
        copy.write_bytes(backup.SQLITE)
        copy.with_name(copy.name + "-wal").hardlink_to(other)
        with self.assertRaises(backup.BackupError):
            backup.inventory(self.state, live=True)
        with self.assertRaises(backup.BackupError):
            backup.database_copy(copy, backup.MAX_RAW)
        self.assertEqual(other.read_bytes(), b"unrelated sentinel")

    def test_no_follow_symlink_directories(self):
        try:
            (self.state / "redirect").symlink_to(self.archives, target_is_directory=True)
        except (OSError, NotImplementedError):
            if os.name != "nt":
                self.skipTest("directory symlinks require platform support")
            link = self.state / "redirect"
            result = subprocess.run([
                "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                "$ErrorActionPreference='Stop'; New-Item -ItemType Junction -Path $env:AV_TEST_LINK "
                "-Target $env:AV_TEST_END | Out-Null",
            ], env={**os.environ, "AV_TEST_LINK":str(link), "AV_TEST_END":str(self.archives)},
                creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True)
            if result.returncode:
                self.skipTest("no permission for symlinks or directory junctions")
            self.addCleanup(os.rmdir, link)
        with self.assertRaises(backup.BackupError):
            backup.inventory(self.state, live=True)
        with self.assertRaises(backup.BackupError):
            backup.path_in(self.state, "redirect/file", build=True)
        self.assertFalse((self.archives / "file").exists())

    @unittest.skipUnless(hasattr(sqlite3.Connection, "serialize"), "SQLite serialization required")
    def test_invalid_manifest_never_becomes_a_source(self):
        archive = backup.package(self.state)
        with zipfile.ZipFile(BytesIO(archive)) as z:
            payload = {n:z.read(n) for n in z.namelist()}
        for field, value in [("name","../unrelated"),("name","TOKENS/OWNER"),
                             ("sha256","not-a-hash"),("size",-1),("sqlite","true")]:
            with self.subTest(field=field):
                output = BytesIO()
                meta = json.loads(payload["manifest.json"])
                meta["files"][0][field] = value
                with zipfile.ZipFile(output, "w") as z:
                    for name,data in payload.items():
                        z.writestr(name, json.dumps(meta) if name=="manifest.json" else data)
                with self.assertRaises(backup.BackupError):
                    backup.validate(output.getvalue())

    @unittest.skipUnless(hasattr(sqlite3.Connection, "serialize"), "SQLite serialization required")
    def test_profile_changes_abort_before_publication(self):
        original = backup.database_copy
        def during_copy(path, limit):
            self.note.write_bytes(b"concurrent edit")
            return original(path, limit)
        with patch.object(backup, "database_copy", during_copy), self.assertRaises(backup.BackupError):
            backup.create(self.state, self.archives)
        self.assertEqual(list(self.archives.iterdir()), [])

    @unittest.skipUnless(os.name == "nt" and hasattr(sqlite3.Connection, "serialize"),
                         "Requires Windows user-scope DPAPI and SQLite serialization")
    def test_windows_account_round_trip_and_two_distinct_extractions(self):
        name = backup.create(self.state, self.archives)
        self.assertTrue(backup.ARCHIVE.fullmatch(name))
        path = self.archives / (name + ".avprofile")
        self.assertNotIn(b"synthetic-profile-fixture", path.read_bytes())
        self.assertEqual(len(list(self.archives.iterdir())), 1)
        self.add("retained")
        one = backup.extract(self.archives, name)
        two = backup.extract(self.archives, name)
        self.assertNotEqual(one, two)
        self.assertEqual((one / "tokens" / "owner").read_bytes(), b"synthetic-profile-fixture")
        self.assertEqual(self.rows(two / "central.sqlite"), [("before",)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM activity").fetchone()[0], 2)
        self.assertEqual(one.parent, self.archives)
        with patch.object(backup, "check_database", side_effect=backup.BackupError), self.assertRaises(backup.BackupError):
            backup.extract(self.archives, name)
        self.assertEqual(len(list(self.archives.glob("restore-*.partial"))), 1)
        self.assertEqual(len(list(self.archives.glob("restore-*"))), 3)

    @unittest.skipUnless(hasattr(sqlite3.Connection, "serialize"), "SQLite serialization required")
    def test_verify_original_upgrade_fails_when_files_change(self):
        tag = "avalon-350-to-351-20261219-123456"
        folder = self.archives / tag
        for title,index,key in (("before","plan.json","private"),("checkpoint","checkpoint.json","files")):
            sub = folder / title
            sub.mkdir(parents=True)
            (folder / index).write_text(json.dumps({key:{}}), encoding="utf-8")
            with self.assertRaises(backup.BackupError):
                backup.verify_upgrade(self.archives, tag)
            data = {"item.txt":b"old", "tokens/owner":b"owner-fixture", "central.sqlite-wal":b"",
                    "central.sqlite":backup.database_copy(self.state / "central.sqlite", backup.MAX_RAW)}
            (sub / "tokens").mkdir()
            for name,raw in data.items():
                (sub / name).write_bytes(raw)
            (folder / index).write_text(json.dumps({key:{name:backup.digest(raw) for name,raw in data.items()}}),
                                        encoding="utf-8")
        backup.verify_upgrade(self.archives, tag)
        journal = folder / "before" / "central.sqlite-wal"
        journal.write_bytes(b"active journal")
        basis = folder / "plan.json"
        prior = basis.read_bytes()
        meta = json.loads(prior)
        meta["private"]["central.sqlite-wal"] = backup.digest(journal.read_bytes())
        basis.write_text(json.dumps(meta), encoding="utf-8")
        with self.assertRaisesRegex(backup.BackupError, "非空"):
            backup.verify_upgrade(self.archives, tag)
        journal.write_bytes(b"")
        basis.write_bytes(prior)
        (folder / "checkpoint" / "item.txt").write_bytes(b"edited")
        with self.assertRaises(backup.BackupError):
            backup.verify_upgrade(self.archives, tag)


if __name__ == "__main__":
    unittest.main()
