"""Comprehensive unit tests for macOS backend runtime, launchd service, and P0-3/P1-4 fixes."""
from __future__ import annotations

from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from desk import (
    admin,
    auto_discovery,
    codex_reader,
    discussion,
    enrollment,
    federation_endpoints,
    fs_compat,
    handoff_desktop,
    handoff_mcp,
    member_registry,
    peer_transport,
    roundtable_orchestrator,
    service,
)
from desk.runtime import OwnerBusy, owner_file
from saber_agent import __main__ as saber_main


class _PosixOsProxy:
    """Delegate all `os` attributes to real `os` while reporting `name == 'posix'` without breaking pathlib."""

    name = "posix"

    def __getattr__(self, item: str):
        return getattr(os, item)


def _load_avalon_hook_module():
    hook_path = (
        Path(__file__).resolve().parents[1]
        / "integrations"
        / "antigravity-plugin"
        / "scripts"
        / "avalon_hook.py"
    )
    spec = importlib.util.spec_from_file_location("avalon_hook_test_mod", hook_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev_no_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev_no_bytecode
    return mod


class FsCompatMacOSTests(unittest.TestCase):
    def test_terminate_pid_tree_falls_back_to_os_kill_on_killpg_esrch(self):
        killpg_mock = MagicMock(side_effect=ProcessLookupError("no such process group"))
        kill_mock = MagicMock()
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        with (
            patch.object(fs_compat.os, "name", "posix"),
            patch.object(fs_compat.os, "killpg", killpg_mock, create=True),
            patch.object(fs_compat.os, "kill", kill_mock),
        ):
            ok = fs_compat.terminate_pid_tree(4242, force=True)
        self.assertTrue(ok)
        killpg_mock.assert_called_once_with(4242, sigkill)
        kill_mock.assert_called_once_with(4242, sigkill)

    def test_terminate_pid_tree_returns_true_when_both_killpg_and_kill_raise_esrch(self):
        killpg_mock = MagicMock(side_effect=ProcessLookupError("no pg"))
        kill_mock = MagicMock(side_effect=ProcessLookupError("already dead"))
        with (
            patch.object(fs_compat.os, "name", "posix"),
            patch.object(fs_compat.os, "killpg", killpg_mock, create=True),
            patch.object(fs_compat.os, "kill", kill_mock),
        ):
            self.assertTrue(fs_compat.terminate_pid_tree(9999, force=False))
        killpg_mock.assert_called_once_with(9999, signal.SIGTERM)
        kill_mock.assert_called_once_with(9999, signal.SIGTERM)

    def test_terminate_process_tree_falls_back_to_proc_kill_and_terminate_on_killpg_esrch(self):
        proc_force = MagicMock()
        proc_force.pid = 7777
        proc_force.poll.return_value = None

        proc_grace = MagicMock()
        proc_grace.pid = 8888
        proc_grace.poll.return_value = None

        killpg_mock = MagicMock(side_effect=ProcessLookupError("not a group leader"))
        with (
            patch.object(fs_compat.os, "name", "posix"),
            patch.object(fs_compat.os, "killpg", killpg_mock, create=True),
        ):
            fs_compat.terminate_process_tree(proc_force, force=True)
            fs_compat.terminate_process_tree(proc_grace, force=False)

        proc_force.kill.assert_called_once()
        proc_force.terminate.assert_not_called()
        proc_grace.terminate.assert_called_once()
        proc_grace.kill.assert_not_called()

    def test_macos_extra_search_dirs_and_nvm_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            nvm_bin = fake_home / ".nvm" / "versions" / "node" / "v22.14.0" / "bin"
            nvm_bin.mkdir(parents=True)
            dirs = fs_compat.macos_extra_search_dirs(home=fake_home)
            posix_dirs = [d.as_posix() for d in dirs]
            for expected in (
                "/opt/homebrew/bin",
                "/opt/homebrew/sbin",
                "/usr/local/bin",
                (fake_home / ".local" / "bin").as_posix(),
                (fake_home / ".cargo" / "bin").as_posix(),
                (fake_home / ".npm-global" / "bin").as_posix(),
                (fake_home / ".bun" / "bin").as_posix(),
                "/Applications/Cursor.app/Contents/Resources/app/bin",
                "/Applications/Visual Studio Code.app/Contents/Resources/app/bin",
                "/Applications/Windsurf.app/Contents/Resources/app/bin",
                nvm_bin.as_posix(),
            ):
                self.assertIn(expected, posix_dirs)

    def test_augmented_path_env_and_which_cross_platform_on_darwin(self):
        with tempfile.TemporaryDirectory() as tmp:
            brew_bin = Path(tmp) / "opt_homebrew_bin"
            brew_bin.mkdir()
            fake_cli = brew_bin / "demo-agent-cli"
            fake_cli.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(fake_cli, 0o755)

            with patch.object(sys, "platform", "darwin"):
                env = fs_compat.augmented_path_env(
                    {"PATH": "/usr/bin:/bin"},
                    home=PurePosixPath("/Users/alice"),
                )
                parts = env["PATH"].split(":")
                self.assertIn("/usr/bin", parts)
                self.assertIn("/opt/homebrew/bin", parts)
                self.assertIn("/opt/homebrew/sbin", parts)
                self.assertIn("/usr/local/bin", parts)
                self.assertIn("/Users/alice/.local/bin", parts)

                resolved = fs_compat.which_cross_platform(
                    "demo-agent-cli",
                    extra_dirs=[brew_bin],
                    env={"PATH": "/usr/bin:/bin"},
                )
                self.assertIsNotNone(resolved)
                self.assertEqual(Path(resolved).resolve(), fake_cli.resolve())

    def test_open_url_in_browser_platforms_and_validation(self):
        with patch.object(sys, "platform", "darwin"):
            self.assertEqual(
                fs_compat.open_url_in_browser("http://127.0.0.1:8765/"),
                ["open", "http://127.0.0.1:8765/"],
            )
        with self.assertRaises(ValueError):
            fs_compat.open_url_in_browser("javascript:alert(1)")
        with self.assertRaises(ValueError):
            fs_compat.open_url_in_browser("http://127.0.0.1:8765/\nopen")


class MacOSLaunchdAndServiceP14Tests(unittest.TestCase):
    def _make_args(self, root: Path, **overrides) -> Namespace:
        state = root / "状态 目录"
        state.mkdir(parents=True, exist_ok=True)
        catalog = root / "projects catalog.json"
        if not catalog.exists():
            catalog.write_text('{"projects":[]}', encoding="utf-8")
        base = dict(
            operation="render-launchd",
            state=state,
            catalog=catalog,
            port=8765,
            pair=False,
            feishu_config=None,
            mobile_config=None,
            model_gateway_config=None,
            model_gateway_port=8771,
            model_gateway_host=None,
            model_gateway_allow_private_network=False,
            worker=["backend=codex"],
            worker_catalog=[],
            saber=True,
            saber_port=8779,
            saber_form="knight",
            saber_python=None,
            node_id="mac-knight",
            node_name="Mac Knight",
            label=service.LAUNCHD_LABEL,
        )
        base.update(overrides)
        return Namespace(**base)

    def test_render_launchd_plist_structure_and_escaping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw_cfg = root / "gateway.json"
            gw_cfg.write_text("{}", encoding="utf-8")
            args = self._make_args(
                root,
                model_gateway_config=gw_cfg,
                model_gateway_host="0.0.0.0",
                model_gateway_allow_private_network=True,
            )
            xml_text = service.render_launchd_plist(args, home=PurePosixPath("/Users/alice"))
            parsed = plistlib.loads(xml_text.encode("utf-8"))

            self.assertEqual(parsed["Label"], "org.avalon.relaydesk")
            self.assertTrue(parsed["RunAtLoad"])
            self.assertTrue(parsed["KeepAlive"])
            self.assertEqual(parsed["ThrottleInterval"], 5)
            self.assertEqual(parsed["ExitTimeOut"], 15)
            self.assertEqual(parsed["ProcessType"], "Standard")
            self.assertEqual(parsed["Umask"], 63)

            env_vars = parsed["EnvironmentVariables"]
            self.assertEqual(env_vars["AVALON_LAUNCHD"], "1")
            self.assertEqual(env_vars["PYTHONDONTWRITEBYTECODE"], "1")
            path_parts = env_vars["PATH"].split(":")
            self.assertIn("/opt/homebrew/bin", path_parts)
            self.assertIn("/opt/homebrew/sbin", path_parts)
            self.assertIn("/usr/local/bin", path_parts)
            self.assertIn("/Users/alice/.local/bin", path_parts)
            self.assertIn("/usr/bin", path_parts)

            prog_args = parsed["ProgramArguments"]
            self.assertIn(str(args.state), prog_args)
            self.assertIn("--model-gateway-host", prog_args)
            self.assertIn("0.0.0.0", prog_args)
            self.assertIn("--model-gateway-allow-private-network", prog_args)
            self.assertEqual(parsed["StandardOutPath"], str(args.state / "launchd-stdout.log"))
            self.assertEqual(parsed["StandardErrorPath"], str(args.state / "launchd-stderr.log"))

    def test_install_macos_dispatch_sequence_lock_and_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            args = self._make_args(root, operation="install-macos")

            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                if cmd[:2] == ["launchctl", "bootout"]:
                    # Tolerate "service not loaded" non-zero exit code on bootout.
                    return subprocess.CompletedProcess(cmd, 3, b"", b"Could not find service")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with (
                patch.object(sys, "platform", "darwin"),
                patch.object(service, "_current_macos_uid", return_value=502),
                patch.object(service.Path, "home", return_value=fake_home),
                patch.object(service.subprocess, "run", side_effect=fake_run),
            ):
                res = service.install(args)

            self.assertTrue(res["ok"])
            self.assertTrue(res["installed"])
            self.assertEqual(res["domain"], "gui/502")
            plist_path = fake_home / "Library" / "LaunchAgents" / "org.avalon.relaydesk.plist"
            self.assertTrue(plist_path.is_file())
            if os.name != "nt":
                self.assertEqual(plist_path.stat().st_mode & 0o777, 0o600)
            parsed = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(parsed["Label"], "org.avalon.relaydesk")

            self.assertEqual(
                calls,
                [
                    ["launchctl", "bootout", "gui/502/org.avalon.relaydesk"],
                    ["launchctl", "bootstrap", "gui/502", str(plist_path)],
                    ["launchctl", "enable", "gui/502/org.avalon.relaydesk"],
                    ["launchctl", "kickstart", "-k", "gui/502/org.avalon.relaydesk"],
                ],
            )

            # Concurrent lock check via install-macos.sqlite
            with owner_file(args.state / "install-macos.sqlite"):
                with patch.object(service.subprocess, "run") as run_mock:
                    skipped = service.install_macos(args, home=fake_home)
                run_mock.assert_not_called()
            self.assertTrue(skipped["ok"])
            self.assertTrue(skipped["skipped"])
            self.assertEqual(skipped["reason"], "install_in_progress")

            # Uninstall unloads and removes plist while preserving state data
            marker = args.state / "keep-me.txt"
            marker.write_text("precious", encoding="utf-8")
            uninstall_calls: list[list[str]] = []
            with (
                patch.object(service, "_current_macos_uid", return_value=502),
                patch.object(service.subprocess, "run", side_effect=lambda cmd, **kw: uninstall_calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0)),
            ):
                u_res = service.uninstall_macos(args, home=fake_home)
            self.assertTrue(u_res["ok"])
            self.assertTrue(u_res["removed"])
            self.assertFalse(plist_path.exists())
            self.assertTrue(marker.is_file())
            self.assertEqual(uninstall_calls, [["launchctl", "bootout", "gui/502/org.avalon.relaydesk"]])

    def test_cli_subcommands_render_install_and_uninstall_macos(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            state = root / "state"
            state.mkdir()
            catalog = root / "catalog.json"
            catalog.write_text('{"projects":[]}', encoding="utf-8")

            buf_render = io.StringIO()
            with redirect_stdout(buf_render):
                rc_render = service.main([
                    "render-launchd",
                    "--state", str(state),
                    "--catalog", str(catalog),
                    "--port", "8765",
                ])
            self.assertEqual(rc_render, 0)
            parsed = plistlib.loads(buf_render.getvalue().encode("utf-8"))
            self.assertEqual(parsed["Label"], "org.avalon.relaydesk")

            buf_inst = io.StringIO()
            with (
                patch.object(service.Path, "home", return_value=fake_home),
                patch.object(service, "_current_macos_uid", return_value=501),
                patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
                redirect_stdout(buf_inst),
            ):
                rc_inst = service.main([
                    "install-macos",
                    "--state", str(state),
                    "--catalog", str(catalog),
                    "--port", "8765",
                ])
            self.assertEqual(rc_inst, 0)
            self.assertTrue(json.loads(buf_inst.getvalue())["installed"])

            buf_uninst = io.StringIO()
            with (
                patch.object(service.Path, "home", return_value=fake_home),
                patch.object(service, "_current_macos_uid", return_value=501),
                patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
                redirect_stdout(buf_uninst),
            ):
                rc_uninst = service.main(["uninstall-macos", "--state", str(state)])
            self.assertEqual(rc_uninst, 0)
            self.assertTrue(json.loads(buf_uninst.getvalue())["uninstalled"])

    def test_supervise_enables_rotating_log_writer_under_avalon_launchd(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            stop = threading.Event()
            stop.set()
            orig_out, orig_err = sys.stdout, sys.stderr
            created_writers: list[Path] = []

            real_writer_cls = service._RotatingLogWriter

            class TrackingWriter(real_writer_cls):
                def __init__(self, path, *a, **kw):
                    created_writers.append(Path(path))
                    super().__init__(path, *a, **kw)

            # 1. Without AVALON_LAUNCHD on POSIX non-headless: no rotating log writer created
            env_without = dict(os.environ)
            env_without.pop("AVALON_LAUNCHD", None)
            with (
                patch.object(service, "os", _PosixOsProxy()),
                patch.dict(os.environ, env_without, clear=True),
                patch.object(service, "_RotatingLogWriter", TrackingWriter),
            ):
                service.supervise(state, 8765, {}, stop)
            self.assertEqual(created_writers, [])

            # 2. With AVALON_LAUNCHD=1 on POSIX non-headless: rotating log writer IS enabled
            with (
                patch.object(service, "os", _PosixOsProxy()),
                patch.dict(os.environ, {"AVALON_LAUNCHD": "1"}),
                patch.object(service, "_RotatingLogWriter", TrackingWriter),
            ):
                service.supervise(state, 8765, {}, stop)

            self.assertEqual(created_writers, [state / "service.log"])
            self.assertIs(sys.stdout, orig_out)
            self.assertIs(sys.stderr, orig_err)

    def test_review_p1_4_model_gateway_host_default_none_and_allow_private_passthrough(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw_cfg = root / "gateway.json"
            gw_cfg.write_text(json.dumps({"host": "100.64.0.9", "allow_private_network": True}), encoding="utf-8")

            # 1. Default (model_gateway_host=None): NEVER overrides gateway.json with --host
            args = self._make_args(root, model_gateway_config=gw_cfg, model_gateway_host=None)
            progs = service.components(args)
            gw_cmd = progs["model-gateway"]
            self.assertNotIn("--host", gw_cmd)
            self.assertNotIn("--allow-private-network", gw_cmd)
            self.assertEqual(gw_cmd[gw_cmd.index("--port") + 1], "8771")
            # Saber derives connect host from gateway.json when --model-gateway-host is omitted
            self.assertIn("http://100.64.0.9:8771/v1", progs["saber"])
            argv = service.build_service_argv(args)
            self.assertNotIn("--model-gateway-host", argv)
            self.assertNotIn("--model-gateway-allow-private-network", argv)

            # 2. Explicit host + allow-private-network passthrough
            args.model_gateway_host = "0.0.0.0"
            args.model_gateway_allow_private_network = True
            progs2 = service.components(args)
            gw_cmd2 = progs2["model-gateway"]
            self.assertEqual(gw_cmd2[gw_cmd2.index("--host") + 1], "0.0.0.0")
            self.assertIn("--allow-private-network", gw_cmd2)
            self.assertIn("http://127.0.0.1:8771/v1", progs2["saber"])
            unit = service.render_unit(args)
            self.assertIn('"--model-gateway-host" "0.0.0.0"', unit)
            self.assertIn('"--model-gateway-allow-private-network"', unit)


class EnrollmentLibreSSLFallbackTests(unittest.TestCase):
    def test_tls_material_falls_back_to_cryptography_when_openssl_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "tls"
            target.mkdir()
            err = subprocess.CalledProcessError(1, ["openssl", "req", "-addext"], stderr=b"unknown option -addext")
            with (
                patch.object(enrollment.shutil, "which", return_value="/usr/bin/openssl"),
                patch.object(enrollment.subprocess, "run", side_effect=err) as run_mock,
            ):
                enrollment.tls_material(target, "192.168.1.42", days=5)

            run_mock.assert_called_once()
            self.assertTrue((target / "pickup" / "ca.pem").is_file())
            self.assertTrue((target / "server.key").is_file())
            self.assertTrue((target / "server.pem").is_file())
            self.assertIn(b"BEGIN CERTIFICATE", (target / "server.pem").read_bytes())


class FederationMacOSNetworkTests(unittest.TestCase):
    SAMPLE_MACOS_IFCONFIG = """\
lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.1.42 netmask 0xffffff00 broadcast 192.168.1.255
\tstatus: active
en1: flags=8822<BROADCAST,SMART,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.1.99 netmask 0xffffff00 broadcast 192.168.1.255
\tstatus: inactive
bridge100: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.64.1 netmask 0xffffff00 broadcast 192.168.64.255
utun3: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280
\tinet 100.64.0.12 --> 100.64.0.12 netmask 0xffffffff
utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1500
\tinet 198.18.0.1 --> 198.18.0.1 netmask 0xffff0000
"""

    def test_parse_macos_ifconfig_and_ranking(self):
        parsed = federation_endpoints._parse_macos_ifconfig_output(self.SAMPLE_MACOS_IFCONFIG)
        by_ip = {item["ip"]: item for item in parsed}
        self.assertEqual(set(by_ip), {"192.168.1.42", "192.168.64.1", "100.64.0.12"})

        en0 = by_ip["192.168.1.42"]
        self.assertEqual(en0["interface"], "en0")
        self.assertEqual(en0["kind"], "lan")
        self.assertEqual(en0["prefixlen"], 24)
        self.assertEqual(en0["broadcast"], "192.168.1.255")
        self.assertFalse(en0["is_virtual"])

        bridge = by_ip["192.168.64.1"]
        self.assertEqual(bridge["interface"], "bridge100")
        self.assertTrue(bridge["is_virtual"])

        ts = by_ip["100.64.0.12"]
        self.assertEqual(ts["interface"], "utun3")
        self.assertEqual(ts["kind"], "tailscale")
        self.assertEqual(ts["prefixlen"], 32)
        self.assertTrue(ts["is_virtual"])

        # End-to-end enumerate_local_network_interfaces under darwin puts en0 physical LAN first
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(federation_endpoints, "_macos_getifaddrs_ipv4_interfaces", return_value=[]),
            patch.object(federation_endpoints, "_macos_ifconfig_ipv4_interfaces", return_value=parsed),
            patch.object(federation_endpoints, "_udp_route_probe_ipv4", return_value={"192.168.1.42"}),
            patch.object(federation_endpoints.socket, "getaddrinfo", return_value=[]),
            patch.object(federation_endpoints.socket, "gethostbyname_ex", return_value=("mac", [], [])),
        ):
            ranked = federation_endpoints.enumerate_local_network_interfaces()
        self.assertEqual([item["ip"] for item in ranked], ["192.168.1.42", "192.168.64.1", "100.64.0.12"])

    def test_find_tailscale_cli_reuses_tailscale_auto_on_macos(self):
        app_cli = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(federation_endpoints.shutil, "which", return_value=None),
            patch.object(Path, "is_file", lambda self_p: self_p.as_posix() == app_cli),
        ):
            self.assertEqual(federation_endpoints._find_tailscale_cli(), app_cli)


class CrossModuleMacOSAdaptationsTests(unittest.TestCase):
    def test_handoff_desktop_graphical_launcher_on_macos(self):
        with patch.object(sys, "platform", "darwin"):
            self.assertEqual(handoff_desktop.graphical_launcher(), ["open"])

    def test_host_location_labels_report_macos(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            with (
                patch.object(auto_discovery, "os", _PosixOsProxy()),
                patch.object(sys, "platform", "darwin"),
            ):
                admin.ensure_saber_identity(state, form_id="knight")
                ids = json.loads((state / "identities.json").read_text(encoding="utf-8"))
                self.assertEqual(ids["saber"]["location"], "macOS")

                handoff_mcp.init_actor(state, "mac-agent", name="Mac Agent")
                ids2 = json.loads((state / "identities.json").read_text(encoding="utf-8"))
                self.assertEqual(ids2["mac-agent"]["location"], "macOS")

                reg = member_registry.MemberRegistry(state / "central.sqlite", state_dir=state)
                created = reg.create_member({"id": "mac-reviewer", "display_name": "Mac Reviewer"})
                self.assertEqual(created["location"], "macOS")

    def test_handoff_mcp_serve_http_registers_sigterm_graceful_shutdown(self):
        registered: dict[int, object] = {}

        class FakeServer:
            server_port = 8775

            def __init__(self):
                self.shutdown_called = threading.Event()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def serve_forever(self):
                handler = registered.get(signal.SIGTERM)
                self.assert_handler = handler
                assert callable(handler)
                handler(signal.SIGTERM, None)
                self.shutdown_called.wait(timeout=2.0)

            def shutdown(self):
                self.shutdown_called.set()

        fake_srv = FakeServer()

        def fake_signal(sig, fn):
            registered[sig] = fn
            return signal.SIG_DFL

        with (
            patch.object(handoff_mcp, "is_supervised_process", return_value=True),
            patch.object(handoff_mcp, "create_http_server", return_value=fake_srv),
            patch.object(handoff_mcp.signal, "getsignal", return_value=signal.SIG_DFL),
            patch.object(handoff_mcp.signal, "signal", side_effect=fake_signal),
            redirect_stdout(io.StringIO()),
        ):
            handoff_mcp.main(["serve-http", "--port", "8775"])

        self.assertIn(signal.SIGTERM, registered)
        self.assertIn(signal.SIGINT, registered)
        self.assertTrue(fake_srv.shutdown_called.is_set())

    def test_peer_transport_lan_discovery_sets_so_reuseport_best_effort(self):
        fake_sock = MagicMock()
        fake_sock.getsockname.return_value = ("0.0.0.0", 8769)
        fake_sock.recvfrom.side_effect = OSError("closed")

        svc = peer_transport.LanDiscoveryService(
            port=0,
            bind_host="127.0.0.1",
            node_id_fn=lambda: "mac-node",
            peer_port_fn=lambda: 8768,
            pair_open_fn=lambda: False,
        )
        with (
            patch.object(peer_transport.socket, "socket", return_value=fake_sock),
            patch.object(peer_transport.socket, "SO_REUSEPORT", 15, create=True),
        ):
            ok = svc.start()
            svc.stop()

        self.assertTrue(ok)
        fake_sock.setsockopt.assert_any_call(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        fake_sock.setsockopt.assert_any_call(socket.SOL_SOCKET, 15, 1)

    def test_codex_reader_and_roundtable_use_which_cross_platform(self):
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(codex_reader, "which_cross_platform", return_value="/opt/homebrew/bin/codex") as w_mock,
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("RELAY_CODEX_EXE", None)
            self.assertEqual(codex_reader.codex_command(), ["/opt/homebrew/bin/codex"])
        w_mock.assert_called_once_with("codex")

        drv = roundtable_orchestrator.LocalCLIDriver()
        self.assertIs(drv._which, fs_compat.which_cross_platform)
        with (
            patch.object(sys, "platform", "darwin"),
            patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "RELAY_SECRET": "x"}, clear=True),
        ):
            clean = roundtable_orchestrator._clean_env()
        self.assertNotIn("RELAY_SECRET", clean)
        self.assertIn("/opt/homebrew/bin", clean["PATH"])

    def test_discussion_openai_compat_proxy_only_bypassed_for_local_hosts(self):
        captured_handlers: list[tuple[str, list[type]]] = []

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _n=-1):
                return json.dumps({
                    "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]
                }).encode("utf-8")

        def make_opener(label):
            def _build_opener(*handlers):
                captured_handlers.append((label, [type(h) for h in handlers]))
                opener = MagicMock()
                opener.open.return_value = FakeResp()
                return opener
            return _build_opener

        with patch.object(discussion.request, "build_opener", side_effect=make_opener("local")):
            self.assertEqual(
                discussion.openai_compat_reply("m1", "hi", base_url="http://127.0.0.1:8771/v1", api_key="k"),
                "ok",
            )
        with patch.object(discussion.request, "build_opener", side_effect=make_opener("remote")):
            self.assertEqual(
                discussion.openai_compat_reply("m1", "hi", base_url="https://api.example.com/v1", api_key="k"),
                "ok",
            )

        self.assertEqual(captured_handlers[0][0], "local")
        self.assertIn(discussion.request.ProxyHandler, captured_handlers[0][1])
        self.assertEqual(captured_handlers[1][0], "remote")
        self.assertNotIn(discussion.request.ProxyHandler, captured_handlers[1][1])

    def test_saber_main_catches_owner_busy_and_returns_exit_code_2(self):
        err_buf = io.StringIO()
        with (
            patch.object(saber_main, "SaberRuntime", return_value=MagicMock()),
            patch.object(saber_main, "SaberDaemonServer", side_effect=OwnerBusy("port 8779 busy")),
            redirect_stderr(err_buf),
        ):
            rc = saber_main.main(["--port", "8779"])
        self.assertEqual(rc, 2)
        self.assertIn("port 8779 busy", err_buf.getvalue())

    def test_avalon_hook_includes_macos_application_support_token_path(self):
        hook = _load_avalon_hook_module()
        fake_home = Path("/Users/alice")
        with (
            patch.object(sys, "platform", "darwin"),
            patch.dict(os.environ, {}, clear=True),
            patch.object(hook.Path, "home", return_value=fake_home),
        ):
            paths = hook._candidate_token_paths("antigravity")
        expected = fake_home / "Library" / "Application Support" / "Avalon" / ".relay" / "tokens" / "antigravity"
        self.assertIn(expected, paths)
        self.assertEqual(paths[0], expected)


if __name__ == "__main__":
    unittest.main()
