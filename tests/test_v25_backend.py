"""Unit tests for Avalon v2.5 backend fixes and first-class Antigravity worker support."""
from argparse import Namespace
import asyncio
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from uuid import uuid4

from desk import cloud_pages as proof
from desk import handoff_mcp
from desk import pages_bridge
from desk import sqlite_compat
from desk.cloud_actor import Mailbox
from desk.cloud_worker import prepare_mailbox
from desk.codex_reader import CodexOutcomeUnknown, CodexReadError
from desk.discussion import cli_reply, discuss
from desk.model_usage import UsageLedger
from desk.service import components
from desk.store import Store
from desk.worker import ADAPTERS, Catalog, Journal, RemoteError, VersionAdapter


MOCK_PROC_MOUNTS = "\n".join([
    "/dev/sda2 / ext4 rw,relatime 0 0",
    "tmpfs /dev/shm tmpfs rw,nosuid,nodev 0 0",
    "/dev/sdb1 /media/testuser/Data ntfs3 rw,relatime 0 0",
    "/dev/sdc1 /mnt/My\\040NTFS\\040Disk fuseblk rw,relatime 0 0",
    "systemd-1 /mnt/overlaid autofs rw 0 0",
    "/dev/sdb1 /mnt/overlaid ntfs3 rw,relatime 0 0",
]) + "\n"


class SqliteCompatTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Linux /proc/mounts parser is POSIX-only")
    def test_filesystem_type_and_supports_wal_shm(self):
        with tempfile.TemporaryDirectory() as tmp:
            mounts = Path(tmp) / "mounts"
            mounts.write_text(MOCK_PROC_MOUNTS, encoding="utf-8")

            self.assertEqual(
                sqlite_compat.filesystem_type("/var/lib/avalon/central.sqlite", mounts_path=mounts),
                "ext4",
            )
            self.assertTrue(
                sqlite_compat.supports_wal_shm("/var/lib/avalon/central.sqlite", mounts_path=mounts)
            )

            self.assertEqual(
                sqlite_compat.filesystem_type("/media/testuser/Data/relay/central.sqlite", mounts_path=mounts),
                "ntfs3",
            )
            self.assertFalse(
                sqlite_compat.supports_wal_shm("/media/testuser/Data/relay/central.sqlite", mounts_path=mounts)
            )

            # Prefix boundary: /media/testuser/Data2 must match '/', not '/media/testuser/Data'.
            self.assertEqual(
                sqlite_compat.filesystem_type("/media/testuser/Data2/db.sqlite", mounts_path=mounts),
                "ext4",
            )

            # Octal \040 space escapes in /proc/mounts.
            self.assertEqual(
                sqlite_compat.filesystem_type("/mnt/My NTFS Disk/sub/usage.sqlite", mounts_path=mounts),
                "fuseblk",
            )
            self.assertFalse(
                sqlite_compat.supports_wal_shm("/mnt/My NTFS Disk/sub/usage.sqlite", mounts_path=mounts)
            )

            # Later mount shadowing earlier autofs mount at the same mountpoint.
            self.assertEqual(
                sqlite_compat.filesystem_type("/mnt/overlaid/central.sqlite", mounts_path=mounts),
                "ntfs3",
            )
            self.assertFalse(
                sqlite_compat.supports_wal_shm("/mnt/overlaid/central.sqlite", mounts_path=mounts)
            )

            # In-memory paths skip mount lookup cleanly.
            self.assertIsNone(sqlite_compat.filesystem_type(":memory:", mounts_path=mounts))
            self.assertFalse(sqlite_compat.supports_wal_shm(":memory:", mounts_path=mounts))

    def test_configure_connection_ntfs_delete_and_ext4_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            ntfs_db = Path(tmp) / "ntfs.sqlite"
            ext4_db = Path(tmp) / "ext4.sqlite"

            with patch.object(sqlite_compat, "supports_wal_shm", return_value=False):
                with closing(sqlite3.connect(ntfs_db, timeout=10)) as conn:
                    mode = sqlite_compat.configure_connection(
                        conn, ntfs_db, timeout_ms=10000, set_journal=True, synchronous="NORMAL"
                    )
                    self.assertEqual(mode, "delete")
                    self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                    self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 10000)
                    self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)

            with patch.object(sqlite_compat, "supports_wal_shm", return_value=True):
                with closing(sqlite3.connect(ext4_db, timeout=10)) as conn:
                    mode = sqlite_compat.configure_connection(
                        conn, ext4_db, timeout_ms=10000, set_journal=True
                    )
                    self.assertEqual(mode, "wal")
                    self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                    self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 10000)

    def test_configure_connection_falls_back_to_delete_on_wal_shmmap_error(self):
        executed = []

        class FakeCursor:
            def __init__(self, value):
                self._value = value

            def fetchone(self):
                return (self._value,)

        class FakeConn:
            def execute(self, sql):
                executed.append(sql)
                if sql == "PRAGMA journal_mode=WAL":
                    raise sqlite3.OperationalError("disk I/O error")
                if sql == "PRAGMA journal_mode=DELETE":
                    return FakeCursor("delete")
                return FakeCursor("ok")

        with patch.object(sqlite_compat, "supports_wal_shm", return_value=True):
            mode = sqlite_compat.configure_connection(
                FakeConn(), Path("/var/tmp/fake.sqlite"), timeout_ms=10000, set_journal=True
            )
        self.assertEqual(mode, "delete")
        self.assertEqual(executed, [
            "PRAGMA busy_timeout=10000",
            "PRAGMA journal_mode=WAL",
            "PRAGMA journal_mode=DELETE",
        ])

    def test_store_and_usage_ledger_apply_sqlite_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identities = {"owner": {"role": "user", "scopes": ["demo"]}}
            with patch.object(sqlite_compat, "supports_wal_shm", return_value=False):
                store = Store(root / "central.sqlite", identities)
                with closing(store._connect()) as conn:
                    self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 10000)
                    self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                    self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")

                ledger = UsageLedger(root / "usage.sqlite")
                try:
                    self.assertEqual(ledger._conn.execute("PRAGMA busy_timeout").fetchone()[0], 10000)
                    self.assertEqual(ledger._conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                finally:
                    ledger.close()

            mem_ledger = UsageLedger(":memory:")
            self.addCleanup(mem_ledger.close)
            self.assertEqual(mem_ledger._conn.execute("PRAGMA busy_timeout").fetchone()[0], 10000)


class PagesBridgeBackoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.private = self.root / "private"
        self.box = Mailbox(prepare_mailbox(self.root / "box", "dot"), "dot")
        self.db = proof.journal(self.private, self.box)
        self.addCleanup(self.db.close)
        pages_bridge.setup(self.db)
        task = str(uuid4())
        req = {
            "actor": "dot",
            "thread": str(uuid4()),
            "task": task,
            "v": 1,
            "stage": "answer",
            "prompt": "测试问题",
            "challenge": secrets.token_urlsafe(24),
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        (self.box.requests / f"{task}.json").write_text(json.dumps(req), encoding="utf-8")

    def test_capability_error_subclass_and_backoff_schedule(self):
        self.assertTrue(issubclass(pages_bridge.CapabilityUnavailableError, pages_bridge.BridgeError))
        self.assertEqual(pages_bridge.capability_backoff_seconds(0), 0)
        self.assertEqual(pages_bridge.capability_backoff_seconds(1), 300)
        self.assertEqual(pages_bridge.capability_backoff_seconds(2), 600)
        self.assertEqual(pages_bridge.capability_backoff_seconds(3), 900)
        self.assertEqual(pages_bridge.capability_backoff_seconds(4), 900)
        self.assertEqual(pages_bridge.capability_backoff_seconds(10), 900)

    def test_run_mode_dedups_logs_backs_off_and_resets_after_success(self):
        sleeps = []
        stderr = io.StringIO()
        missing_a = pages_bridge.CapabilityUnavailableError("缺少 get_page_sharing 工具")
        missing_b = pages_bridge.CapabilityUnavailableError("缺少 codex_apps 注册")

        class FakeSession:
            def __init__(self, outcome):
                self.outcome = outcome

            def __enter__(self):
                if isinstance(self.outcome, BaseException):
                    raise self.outcome
                return self

            def __exit__(self, *exc):
                return False

        # 1st..4th fail (3 same message, 1 new message), 5th succeeds then hits TransportError, 6th fails -> reset to 300s.
        outcomes = [missing_a, missing_a, missing_a, missing_b, "ok", missing_a]
        idx = {"n": 0}

        def factory(_proxy=False):
            i = idx["n"]
            idx["n"] += 1
            return FakeSession(outcomes[i])

        def fake_sweep(_api, _db, _box, _target):
            raise pages_bridge.TransportError("transient disconnect")

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 6:
                raise KeyboardInterrupt

        argv = [
            "--mailbox", str(self.box.root),
            "--private-dir", str(self.private),
            "--page", "p1", "--block", "b1", "--owner", "o1",
            "--interval", "45",
            "run",
        ]
        with (
            patch("desk.pages_bridge.AppServer", side_effect=factory),
            patch("desk.pages_bridge.sweep", side_effect=fake_sweep),
            patch("desk.pages_bridge.time.sleep", side_effect=fake_sleep),
            patch("sys.stderr", stderr),
        ):
            rc = pages_bridge.main(argv)

        self.assertEqual(rc, 0)
        # Backoff: 300, 600, 900, 900 (new error msg), 45 (TransportError after success), 300 (reset!)
        self.assertEqual(sleeps, [300, 600, 900, 900, 45, 300])
        lines = [line for line in stderr.getvalue().splitlines() if line.strip()]
        # missing_a logged once initially + once after reset; missing_b logged once; transient logged once.
        self.assertEqual(sum("缺少 get_page_sharing 工具" in line for line in lines), 2)
        self.assertEqual(sum("缺少 codex_apps 注册" in line for line in lines), 1)
        self.assertEqual(sum("transient disconnect" in line for line in lines), 1)

    def test_probe_check_once_still_return_nonzero_immediately(self):
        err = pages_bridge.CapabilityUnavailableError("缺少 get_page_sharing 工具")
        for mode_argv in (
            ["probe"],
            ["--mailbox", str(self.box.root), "--private-dir", str(self.private),
             "--page", "p1", "--block", "b1", "--owner", "o1", "check"],
            ["--mailbox", str(self.box.root), "--private-dir", str(self.private),
             "--page", "p1", "--block", "b1", "--owner", "o1", "once"],
        ):
            stderr = io.StringIO()
            with (
                patch("desk.pages_bridge.AppServer", side_effect=err),
                patch("desk.pages_bridge.time.sleep", side_effect=AssertionError("should not sleep")),
                patch("sys.stderr", stderr),
            ):
                rc = pages_bridge.main(mode_argv)
            self.assertEqual(rc, 2)
            self.assertIn("缺少 get_page_sharing 工具", stderr.getvalue())


class HandoffMCPHeartbeatTests(unittest.TestCase):
    def test_presence_heartbeat_pings_and_survives_transient_errors(self):
        calls = []

        class StubClient:
            def call(self, route, data=None):
                calls.append((route, data))
                if len(calls) == 2:
                    raise RemoteError("temporary 503", 503)
                if len(calls) == 3:
                    raise OSError("network reset")
                return {"id": "antigravity"}

        bridge = types.SimpleNamespace(client=StubClient())

        async def run():
            task = asyncio.create_task(handoff_mcp.presence_heartbeat(bridge, 0.015))
            try:
                for _ in range(50):
                    if len(calls) >= 4:
                        break
                    await asyncio.sleep(0.01)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(run())
        self.assertGreaterEqual(len(calls), 4)
        self.assertTrue(all(route == "/api/me" and data is None for route, data in calls))

    def test_serve_stdio_runs_and_cancels_heartbeat_and_respects_disable(self):
        calls = []

        class StubClient:
            def call(self, route, data=None):
                calls.append(route)
                return {"id": "antigravity"}

        bridge = types.SimpleNamespace(client=StubClient())

        class FakeServer:
            def create_initialization_options(self):
                return {}

            async def run(self, _incoming, _outgoing, _opts):
                await asyncio.sleep(0.12)

        @asynccontextmanager
        async def fake_stdio_server():
            yield object(), object()

        fake_mcp = types.ModuleType("mcp")
        fake_mcp.stdio_server = fake_stdio_server

        with (
            patch.dict(sys.modules, {"mcp": fake_mcp}),
            patch.object(handoff_mcp, "build_server", return_value=FakeServer()),
        ):
            asyncio.run(handoff_mcp.serve_stdio(bridge, heartbeat_seconds=0.015))
            self.assertGreaterEqual(len(calls), 2)
            self.assertTrue(all(route == "/api/me" for route in calls))

            calls.clear()
            asyncio.run(handoff_mcp.serve_stdio(bridge, heartbeat_seconds=0))
            self.assertEqual(calls, [])


class AntigravityWorkerTests(unittest.TestCase):
    def test_cli_reply_antigravity_success_and_env_stripping(self):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["kwargs"] = kwargs
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='[log] init\n{"conversation_id":"conv-test-001","status":"SUCCESS","response":"  核验通过  ","num_turns":1}\n',
                stderr="",
            )

        with (
            patch("desk.discussion.shutil.which", return_value="/usr/local/bin/agy"),
            patch.dict(os.environ, {"RELAY_SECRET": "topsecret", "FEISHU_TOKEN": "feishu-secret", "KEEP_ME": "1"}),
            patch("desk.discussion.subprocess.run", side_effect=fake_run),
        ):
            reply = cli_reply("antigravity", "请核对版本")

        self.assertEqual(reply, "核验通过")
        expected_tail = ["-p", "-"] if os.name == "nt" else ["-p=请核对版本"]
        self.assertEqual(seen["cmd"], [
            "/usr/local/bin/agy",
            "--output-format", "json",
            "--disable-slash-commands",
            "--sandbox",
            "--print-timeout", "160s",
            *expected_tail,
        ])
        if os.name == "nt":
            self.assertEqual(seen["kwargs"].get("input"), "请核对版本")
        self.assertEqual(seen["kwargs"]["timeout"], 180)
        self.assertNotIn("RELAY_SECRET", seen["kwargs"]["env"])
        self.assertNotIn("FEISHU_TOKEN", seen["kwargs"]["env"])
        self.assertEqual(seen["kwargs"]["env"].get("KEEP_ME"), "1")

    def test_cli_reply_antigravity_errors_and_malformed_output(self):
        error_cases = [
            subprocess.CompletedProcess(["agy"], 0, stdout='{"status":"ERROR","error":"quota"}', stderr=""),
            subprocess.CompletedProcess(["agy"], 1, stdout='{"status":"SUCCESS","response":"ok"}', stderr="err"),
            subprocess.CompletedProcess(["agy"], 1, stdout="", stderr="fatal"),
            subprocess.CompletedProcess(["agy"], 0, stdout='{"status":"SUCCESS","error":"boom","response":"ok"}', stderr=""),
        ]
        for proc in error_cases:
            with patch("desk.discussion.subprocess.run", return_value=proc):
                with self.assertRaises(CodexReadError):
                    cli_reply("antigravity", "test")

        unknown_cases = [
            subprocess.CompletedProcess(["agy"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(["agy"], 0, stdout="not valid json\nstill not json", stderr=""),
            subprocess.CompletedProcess(["agy"], 0, stdout='{"conversation_id":"conv-1"}', stderr=""),
            subprocess.CompletedProcess(["agy"], 0, stdout='{"status":"SUCCESS","response":"   "}', stderr=""),
            subprocess.CompletedProcess(["agy"], 0, stdout='{"status":"SUCCESS","response":42}', stderr=""),
        ]
        for proc in unknown_cases:
            with patch("desk.discussion.subprocess.run", return_value=proc):
                with self.assertRaises(CodexOutcomeUnknown):
                    cli_reply("antigravity", "test")

    def test_discuss_and_version_adapter_route_antigravity(self):
        self.assertEqual(ADAPTERS["antigravity"], "本机 Antigravity (agy)")
        catalog = Catalog(Path(__file__).resolve().parents[1] / "fixtures/catalog.json")
        project = catalog.projects[0]

        task = {
            "id": str(uuid4()),
            "goal": "核对版本",
            "context": "公开讨论",
            "acceptance": "给出版本结论",
            "target": "antigravity",
            "discussion": {"stage": "direct", "question": "", "answer": "", "history": []},
        }
        with patch("desk.discussion.cli_reply", return_value="版本为 0.1.0，来自公开清单。") as mock_cli:
            body = discuss("antigravity", task, project)
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(body["details"]["adapter"], ADAPTERS["antigravity"])
        self.assertEqual(mock_cli.call_args.args[0], "antigravity")

        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "antigravity.sqlite", "antigravity", "local")
            try:
                job = journal.plan(
                    {"id": str(uuid4()), "thread_id": str(uuid4()), "scope": "demo"},
                    project,
                    "antigravity",
                )
                adapter = VersionAdapter("antigravity")
                with patch("desk.discussion.cli_reply", return_value="0.1.0") as mock_cli:
                    result = adapter.inspect(project, job, journal.db)
                self.assertEqual(result["status"], "succeeded")
                self.assertEqual(result["details"]["adapter"], ADAPTERS["antigravity"])
                self.assertEqual(mock_cli.call_args.args[0], "antigravity")

                with patch("desk.discussion.cli_reply", return_value="9.9.9"):
                    with self.assertRaises(CodexReadError):
                        adapter.inspect(project, job, journal.db)
            finally:
                journal.db.close()

    def test_service_components_supports_antigravity_and_rejects_invalid_specs(self):
        base = dict(
            state=Path("/state"),
            catalog=Path("/state/catalog.json"),
            port=8765,
            pair=False,
            feishu_config=None,
            worker_catalog=[],
        )
        # New example workspaces use backend=codex & expert=hermes.
        default_progs = components(Namespace(worker=[], **base))
        self.assertEqual(set(default_progs), {"backend", "expert"})

        # Explicit antigravity=antigravity supported with its own journal.
        agy_progs = components(Namespace(worker=["backend=codex", "expert=hermes", "antigravity=antigravity"], **base))
        self.assertEqual(set(agy_progs), {"backend", "expert", "antigravity"})
        self.assertIn(str(Path("/state") / "antigravity.sqlite"), agy_progs["antigravity"])
        self.assertIn("antigravity", agy_progs["antigravity"])

        # Duplicate actor rejected.
        with self.assertRaisesRegex(ValueError, "antigravity="):
            components(Namespace(worker=["antigravity=antigravity", "antigravity=codex"], **base))

        # Unknown actor rejected.
        with self.assertRaisesRegex(ValueError, "antigravity="):
            components(Namespace(worker=["mystery=antigravity"], **base))

        # Unknown adapter rejected.
        with self.assertRaisesRegex(ValueError, "antigravity="):
            components(Namespace(worker=["antigravity=nonexistent"], **base))


if __name__ == "__main__":
    unittest.main()
