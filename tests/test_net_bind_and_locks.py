"""Unit and live-socket tests for Windows exclusive port binding and service process locks."""
from __future__ import annotations

from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from desk import handoff_mcp, net_bind, peer_transport, service
from desk.fs_compat import terminate_process_tree
from desk.net_bind import (
    ExclusiveTCPServerMixin,
    apply_exclusive_bind,
    service_port_lock,
    service_port_lock_path,
)
from desk.runtime import OwnerBusy, owner_file
from saber_agent.agent import SaberRuntime
from saber_agent.config import SaberConfig
from saber_agent.daemon import SaberDaemonServer, _NativeLiteHTTPServer


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class _SilentHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass


class _ExclusiveTestHTTPServer(ExclusiveTCPServerMixin, ThreadingHTTPServer):
    daemon_threads = True


class NetBindUnitTests(unittest.TestCase):
    def test_service_port_lock_path_canonical_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            p = service_port_lock_path(state, "mcp-http", 8775)
            self.assertEqual(p, state / "mcp-http-8775.lock.sqlite")

            sanitized = service_port_lock_path(state, "../saber/sidecar", 8779)
            self.assertEqual(sanitized.parent, state)
            self.assertEqual(sanitized.name, "saber-sidecar-8779.lock.sqlite")

            for bad_name in ("", "   ", "...", "/"):
                with self.assertRaises(ValueError):
                    service_port_lock_path(state, bad_name, 8775)
            for bad_port in (-1, 65536, True, False):
                with self.assertRaises(ValueError):
                    service_port_lock_path(state, "saber", bad_port)  # type: ignore[arg-type]

    def test_apply_exclusive_bind_nt_and_posix_branches(self):
        apply_exclusive_bind(None)

        sock = MagicMock()
        with patch("desk.net_bind.os.name", "nt"), patch.object(
            net_bind.socket, "SO_EXCLUSIVEADDRUSE", -5, create=True
        ):
            apply_exclusive_bind(sock)
        sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, -5, 1)

        sock_missing_opt = MagicMock()
        with patch("desk.net_bind.os.name", "nt"), patch.object(
            net_bind.socket, "SO_EXCLUSIVEADDRUSE", None, create=True
        ):
            apply_exclusive_bind(sock_missing_opt)
        sock_missing_opt.setsockopt.assert_not_called()

        sock_posix = MagicMock()
        with patch("desk.net_bind.os.name", "posix"), patch.object(
            net_bind.socket, "SO_EXCLUSIVEADDRUSE", -5, create=True
        ):
            apply_exclusive_bind(sock_posix)
        sock_posix.setsockopt.assert_not_called()

    def test_exclusive_mixin_nt_and_posix_server_bind_branches(self):
        observed: list[tuple[bool, bool]] = []

        class _FakeBaseTCPServer:
            allow_reuse_address = True
            allow_reuse_port = True

            def __init__(self):
                self.socket = MagicMock()

            def server_bind(self):
                observed.append((bool(self.allow_reuse_address), bool(self.allow_reuse_port)))

        class _FakeExclusiveServer(ExclusiveTCPServerMixin, _FakeBaseTCPServer):
            allow_reuse_address = True

        # Windows branch: forces allow_reuse_address=False and sets SO_EXCLUSIVEADDRUSE before super().server_bind()
        srv_nt = _FakeExclusiveServer()
        with patch("desk.net_bind.os.name", "nt"), patch.object(
            net_bind.socket, "SO_EXCLUSIVEADDRUSE", -5, create=True
        ):
            srv_nt.server_bind()
        self.assertFalse(srv_nt.allow_reuse_address)
        self.assertEqual(observed[-1], (False, False))
        srv_nt.socket.setsockopt.assert_called_once_with(socket.SOL_SOCKET, -5, 1)

        # POSIX branch: preserves allow_reuse_address=True and never touches SO_EXCLUSIVEADDRUSE
        srv_posix = _FakeExclusiveServer()
        with patch("desk.net_bind.os.name", "posix"), patch.object(
            net_bind.socket, "SO_EXCLUSIVEADDRUSE", -5, create=True
        ):
            srv_posix.server_bind()
        self.assertTrue(srv_posix.allow_reuse_address)
        self.assertEqual(observed[-1][0], True)
        srv_posix.socket.setsockopt.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Live Windows SO_EXCLUSIVEADDRUSE dual-bind check")
    def test_windows_live_double_bind_raises_oserror_no_ghost_bind(self):
        srv1 = _ExclusiveTestHTTPServer(("127.0.0.1", 0), _SilentHandler)
        try:
            port = srv1.server_port
            self.assertFalse(srv1.allow_reuse_address)

            # Second ExclusiveTCPServerMixin server on the same port MUST raise OSError
            with self.assertRaises(OSError):
                _ExclusiveTestHTTPServer(("127.0.0.1", port), _SilentHandler)

            # Even a legacy SO_REUSEADDR=1 socket MUST be blocked by SO_EXCLUSIVEADDRUSE
            rogue = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                rogue.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with self.assertRaises(OSError):
                    rogue.bind(("127.0.0.1", port))
            finally:
                rogue.close()
        finally:
            srv1.server_close()

        # Rebinding immediately after clean close must succeed
        srv2 = _ExclusiveTestHTTPServer(("127.0.0.1", port), _SilentHandler)
        try:
            self.assertEqual(srv2.server_port, port)
        finally:
            srv2.server_close()

    def test_service_servers_inherit_exclusive_mixin_and_block_windows_dual_bind(self):
        self.assertTrue(issubclass(handoff_mcp.MCPHTTPServer, ExclusiveTCPServerMixin))
        self.assertTrue(issubclass(peer_transport.PeerEndpointServer, ExclusiveTCPServerMixin))
        self.assertTrue(issubclass(_NativeLiteHTTPServer, ExclusiveTCPServerMixin))

        if os.name != "nt":
            return

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            # 1. MCPHTTPServer blocks dual bind on Windows
            mcp1 = handoff_mcp.MCPHTTPServer(("127.0.0.1", 0), "http://127.0.0.1:8765", state_dir=state)
            try:
                with self.assertRaises(OSError):
                    handoff_mcp.MCPHTTPServer(
                        ("127.0.0.1", mcp1.server_port), "http://127.0.0.1:8765", state_dir=state
                    )
            finally:
                mcp1.server_close()

            # 2. PeerEndpointServer blocks dual bind on Windows
            peer1 = peer_transport.PeerEndpointServer(
                ("127.0.0.1", 0),
                state_dir=state,
                local_identity_fn=lambda: {"node_id": "test-node", "ed25519_pub": "00" * 32},
            )
            try:
                with self.assertRaises(OSError):
                    peer_transport.PeerEndpointServer(
                        ("127.0.0.1", peer1.server_port),
                        state_dir=state,
                        local_identity_fn=lambda: {"node_id": "test-node", "ed25519_pub": "00" * 32},
                    )
            finally:
                peer1.server_close()

            # 3. _NativeLiteHTTPServer blocks dual bind on Windows
            saber_http1 = _NativeLiteHTTPServer(("127.0.0.1", 0), _SilentHandler)
            try:
                with self.assertRaises(OSError):
                    _NativeLiteHTTPServer(("127.0.0.1", saber_http1.server_port), _SilentHandler)
            finally:
                saber_http1.server_close()


class StandalonePortLockTests(unittest.TestCase):
    def test_handoff_mcp_serve_http_standalone_port_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            port = _pick_free_port()
            lock_path = service_port_lock_path(state, "mcp-http", port)

            # Standalone launch fails fast before binding when port lock is held
            with owner_file(lock_path), patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AVALON_SUPERVISED", None)
                with patch.object(handoff_mcp, "create_http_server") as create_mock:
                    stderr_buf = io.StringIO()
                    with redirect_stderr(stderr_buf), self.assertRaises(SystemExit) as exited:
                        handoff_mcp.main(
                            [
                                "serve-http",
                                "--relay-url",
                                "http://127.0.0.1:8765",
                                "--host",
                                "127.0.0.1",
                                "--port",
                                str(port),
                                "--state",
                                str(state),
                            ]
                        )
                    self.assertEqual(exited.exception.code, 2)
                    self.assertIn("MCP HTTP 启动失败", stderr_buf.getvalue())
                    create_mock.assert_not_called()

            # Under supervisor (`AVALON_SUPERVISED=1`), standalone SQLite port lock is skipped
            with owner_file(lock_path), patch.dict(os.environ, {"AVALON_SUPERVISED": "1"}, clear=False):
                fake_server = MagicMock()
                fake_server.server_port = port
                fake_server.__enter__.return_value = fake_server
                fake_server.__exit__.return_value = False
                fake_server.serve_forever.side_effect = KeyboardInterrupt()
                with patch.object(handoff_mcp, "create_http_server", return_value=fake_server) as create_mock:
                    with redirect_stdout(io.StringIO()):
                        handoff_mcp.main(
                            [
                                "serve-http",
                                "--relay-url",
                                "http://127.0.0.1:8765",
                                "--host",
                                "127.0.0.1",
                                "--port",
                                str(port),
                                "--state",
                                str(state),
                            ]
                        )
                    create_mock.assert_called_once()

    def test_saber_daemon_standalone_port_lock_and_crash_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            port = _pick_free_port()
            lock_path = service_port_lock_path(state, "saber", port)

            # 1. Standalone SaberDaemonServer acquires saber-<port>.lock.sqlite and blocks a duplicate
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AVALON_SUPERVISED", None)
                cfg1 = SaberConfig(state_dir=state, host="127.0.0.1", port=port, enable_sse=False, enable_heartbeat=False)
                rt1 = SaberRuntime(cfg1, force_native_lite=True)
                daemon1 = SaberDaemonServer(rt1, enable_sse=False, enable_heartbeat=False)
                try:
                    self.assertTrue(lock_path.is_file())
                    cfg2 = SaberConfig(
                        state_dir=state, host="127.0.0.1", port=port, enable_sse=False, enable_heartbeat=False
                    )
                    rt2 = SaberRuntime(cfg2, force_native_lite=True)
                    with self.assertRaises(OwnerBusy):
                        SaberDaemonServer(rt2, enable_sse=False, enable_heartbeat=False)
                finally:
                    daemon1.close_cleanly()

                # Lock is released cleanly on close_cleanly()
                with service_port_lock(state, "saber", port):
                    pass

            # 2. Supervised SaberDaemonServer skips standalone SQLite port lock
            with owner_file(lock_path), patch.dict(os.environ, {"AVALON_SUPERVISED": "1"}, clear=False):
                cfg_sup = SaberConfig(
                    state_dir=state, host="127.0.0.1", port=port, enable_sse=False, enable_heartbeat=False
                )
                rt_sup = SaberRuntime(cfg_sup, force_native_lite=True)
                daemon_sup = SaberDaemonServer(rt_sup, enable_sse=False, enable_heartbeat=False)
                try:
                    self.assertEqual(daemon_sup.server_address[1], port)
                finally:
                    daemon_sup.close_cleanly()

            # 3. Abrupt process death (force kill) releases the SQLite port lock with zero zombie lock
            script = (
                "from desk.net_bind import service_port_lock\n"
                "import sys, time\n"
                "with service_port_lock(sys.argv[1], 'saber', int(sys.argv[2])):\n"
                "    print('LOCKED', flush=True)\n"
                "    time.sleep(30)\n"
            )
            with subprocess.Popen(
                [sys.executable, "-c", script, str(state), str(port)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=(os.name != "nt"),
            ) as proc:
                try:
                    assert proc.stdout is not None
                    self.assertEqual(proc.stdout.readline().strip(), "LOCKED")
                    with self.assertRaises(OwnerBusy):
                        with service_port_lock(state, "saber", port):
                            self.fail("must not acquire lock while child process holds it")
                finally:
                    terminate_process_tree(proc, force=True)
                    proc.wait(timeout=10)
            # On Windows, a venv launcher stub may exit milliseconds before the kernel finishes
            # closing the terminated grandchild's SQLite lock handle; allow a short bounded settle.
            deadline = time.monotonic() + 3.0
            while True:
                try:
                    with service_port_lock(state, "saber", port):
                        break
                except OwnerBusy:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)


class ServiceLockAndGatewayHostTests(unittest.TestCase):
    def test_supervise_blocks_on_owner_lock_before_opening_service_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "relay-state"
            state.mkdir()
            log_path = state / "service.log"
            lock_path = state / "service-owner.sqlite"

            # 1. Direct in-process supervise() call: must raise OwnerBusy BEFORE _RotatingLogWriter runs
            with owner_file(lock_path):
                with patch.object(
                    service, "_RotatingLogWriter", side_effect=AssertionError("service.log must not be opened before lock")
                ) as writer_mock:
                    with self.assertRaises(OwnerBusy):
                        service.supervise(state, 8765, {}, threading.Event())
                    writer_mock.assert_not_called()
            self.assertFalse(log_path.exists())

            # 2. Cross-process cold-start race: second `desk.service run` exits with code 2 without creating service.log
            catalog = state / "catalog.json"
            catalog.write_text('{"projects":[]}', encoding="utf-8")
            with owner_file(lock_path):
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-X",
                        "utf8",
                        "-m",
                        "desk.service",
                        "run",
                        "--state",
                        str(state),
                        "--catalog",
                        str(catalog),
                        "--port",
                        "8765",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    check=False,
                )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertFalse(log_path.exists(), "Duplicate supervisor process must exit before touching service.log")

    def test_install_windows_acquires_exclusive_lock_and_skips_when_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "win-state"
            state.mkdir()
            catalog = state / "catalog.json"
            catalog.write_text('{"projects":[]}', encoding="utf-8")
            args = Namespace(
                state=state,
                catalog=catalog,
                port=8765,
                pair=False,
                feishu_config=None,
                mobile_config=None,
                model_gateway_config=None,
                model_gateway_port=8771,
                model_gateway_host="127.0.0.1",
                worker=["backend=codex"],
                worker_catalog=[],
                saber=False,
                saber_port=8779,
                saber_form="traveler",
                saber_python=None,
                node_id="demo-windows",
                at_startup=False,
            )

            # While install-windows.sqlite is held, install_windows skips gracefully without crashing or calling scheduler
            with owner_file(state / "install-windows.sqlite"):
                with patch("desk.windows_startup.scheduler") as sched_mock:
                    res = service.install_windows(args)
                sched_mock.assert_not_called()
            self.assertTrue(res.get("ok"))
            self.assertTrue(res.get("skipped"))
            self.assertEqual(res.get("reason"), "install_in_progress")

            # CLI `install-windows` also exits 0 and prints JSON when lock is busy
            with owner_file(state / "install-windows.sqlite"):
                stdout_buf = io.StringIO()
                with patch("desk.windows_startup.scheduler") as sched_mock, redirect_stdout(stdout_buf):
                    rc = service.main(
                        [
                            "install-windows",
                            "--state",
                            str(state),
                            "--catalog",
                            str(catalog),
                            "--port",
                            "8765",
                        ]
                    )
                sched_mock.assert_not_called()
            self.assertEqual(rc, 0)
            cli_payload = json.loads(stdout_buf.getvalue())
            self.assertTrue(cli_payload.get("skipped"))

            # Once lock is free, install_windows proceeds normally and invokes scheduler
            with patch("desk.windows_startup.scheduler", return_value={"installed": True, "state": "running"}) as sched_mock:
                ok_res = service.install_windows(args)
            sched_mock.assert_called_once()
            self.assertTrue(ok_res.get("installed"))

    def test_model_gateway_host_default_and_passthrough(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            catalog = root / "catalog.json"
            catalog.write_text('{"projects":[]}', encoding="utf-8")
            gw_cfg = root / "gateway.json"
            gw_cfg.write_text("{}", encoding="utf-8")

            # 1. Default host omitted -> do NOT force --host (preserves host configured in gateway.json); unit stays clean
            args = Namespace(
                state=state,
                catalog=catalog,
                port=8765,
                pair=False,
                feishu_config=None,
                worker=["backend=codex"],
                worker_catalog=[],
                model_gateway_config=gw_cfg,
                model_gateway_port=8771,
                saber=True,
                saber_port=8779,
            )
            progs = service.components(args)
            gw_cmd = progs["model-gateway"]
            self.assertNotIn("--host", gw_cmd)
            self.assertNotIn("--allow-private-network", gw_cmd)
            self.assertEqual(gw_cmd[gw_cmd.index("--port") + 1], "8771")
            self.assertIn("http://127.0.0.1:8771/v1", progs["saber"])
            self.assertNotIn("--model-gateway-host", service.build_service_argv(args))
            self.assertNotIn("--model-gateway-allow-private-network", service.build_service_argv(args))

            # 2. Wildcard host 0.0.0.0 + allow_private_network -> passed to desk.model_gateway and persisted in service argv/unit;
            #    local Saber still connects over loopback 127.0.0.1
            args.model_gateway_host = "0.0.0.0"
            args.model_gateway_allow_private_network = True
            progs_wild = service.components(args)
            gw_wild = progs_wild["model-gateway"]
            self.assertEqual(gw_wild[gw_wild.index("--host") + 1], "0.0.0.0")
            self.assertIn("--allow-private-network", gw_wild)
            self.assertIn("http://127.0.0.1:8771/v1", progs_wild["saber"])
            unit_wild = service.render_unit(args)
            self.assertIn('"--model-gateway-host" "0.0.0.0"', unit_wild)
            self.assertIn('"--model-gateway-allow-private-network"', unit_wild)
            args.model_gateway_allow_private_network = False

            # 3. Specific private IP (e.g. Tailscale) -> passed to desk.model_gateway, Saber, and unit
            args.model_gateway_host = "100.64.0.9"
            progs_ts = service.components(args)
            self.assertEqual(progs_ts["model-gateway"][progs_ts["model-gateway"].index("--host") + 1], "100.64.0.9")
            self.assertIn("http://100.64.0.9:8771/v1", progs_ts["saber"])
            self.assertIn('"--model-gateway-host" "100.64.0.9"', service.render_unit(args))

            # 4. CLI `unit` subcommand accepts --model-gateway-host and preserves it in ExecStart
            out = io.StringIO()
            with redirect_stdout(out):
                rc = service.main(
                    [
                        "unit",
                        "--state",
                        str(state),
                        "--catalog",
                        str(catalog),
                        "--port",
                        "8765",
                        "--model-gateway-config",
                        str(gw_cfg),
                        "--model-gateway-port",
                        "8771",
                        "--model-gateway-host",
                        "0.0.0.0",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn('"--model-gateway-host" "0.0.0.0"', out.getvalue())

            # 5. Invalid host strings are rejected cleanly
            for bad_host in ("", "   ", "http://127.0.0.1", "127.0.0.1 --bad", "not-a-valid-ip"):
                args.model_gateway_host = bad_host
                with self.assertRaises(ValueError):
                    service.components(args)


if __name__ == "__main__":
    unittest.main()
