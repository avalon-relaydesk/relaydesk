"""Comprehensive unit tests for v3.6 Phase 1B Tailscale B2 automation (`desk.tailscale_auto`).

Covers:
1. Cross-platform Tailscale CLI auto-detection (PATH, Windows Program Files / LocalAppData, POSIX).
2. `inspect_tailscale_status`: NotInstalled, NeedsLogin, NeedsMachineAuth, Stopped, and Running states,
   including trailing-dot stripping, privacy-safe `tailnet_name`, online-only peer filtering, and Chinese `setup_steps`.
3. `inspect_serve_status` & `ensure_tailscale_serve`: normal auto-setup writing `0600` atomic `runtime-network.json`,
   dry-run (`apply=False`), hard Fail-Closed `AllowFunnel=true` circuit breaker (top-level & nested `Foreground`,
   pre-flight & post-flight), and runner-level prohibition of any `funnel` command.
4. `load_runtime_trusted_hosts` & `is_trusted_loopback_proxy_host`: `(mtime_ns, size)` cache hit/invalidation,
   strict `allow_funnel is False` check, strict lowercase FQDN validation (rejecting `*`, `/`, empty, uppercase, IPs),
   and loopback-only TCP `client_ip` enforcement against DNS Rebinding.
5. `discover_tailscale_avalon_peers`: concurrent `100.64.0.0/10` `/peer/healthz` probing and strict SSRF rejection
   of out-of-range IPs (`127.0.0.1`, `169.254.169.254`, RFC1918, public IPv4, CGNAT boundaries, IPv6).
6. `handle_tailscale_http`: owner-only 403 enforcement, `GET /api/tailscale/status`, `POST /api/tailscale/auto-setup`,
   `POST /api/tailscale/discover-peers`, HTTP method 405 checks, 404, and 400 validation.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
import types
import unittest
from unittest import mock

from desk import tailscale_auto
from desk.store import Fault


def _cleanup_dir(path: Path) -> None:
    for _ in range(10):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            time.sleep(0.05)
    shutil.rmtree(path, ignore_errors=True)


def _sample_running_status_json(
    *,
    self_dns: str = "win-node.example.test.",
    self_ips: list[str] | None = None,
    tailnet_email: str = "owner-demo@example.test",
    magic_suffix: str = "example.test",
    peers: dict | None = None,
) -> str:
    if self_ips is None:
        self_ips = ["100.64.0.10", "2001:db8::10"]
    if peers is None:
        peers = {
            "peer-linux": {
                "HostName": "avalon-demo-linux",
                "DNSName": "linux-node.example.test.",
                "TailscaleIPs": ["100.64.0.20", "2001:db8::20"],
                "Online": True,
                "OS": "linux",
            },
            "peer-offline": {
                "HostName": "cloud-peer",
                "DNSName": "cloud-peer.example.test.",
                "TailscaleIPs": ["100.64.0.30"],
                "Online": False,
                "OS": "linux",
            },
        }
    return json.dumps(
        {
            "BackendState": "Running",
            "MagicDNSSuffix": magic_suffix,
            "CurrentTailnet": {
                "Name": tailnet_email,
                "MagicDNSSuffix": magic_suffix,
                "MagicDNSEnabled": True,
            },
            "Self": {
                "HostName": "WIN-NODE-EXAMPLE",
                "DNSName": self_dns,
                "TailscaleIPs": self_ips,
                "Online": True,
                "OS": "windows",
            },
            "Peer": peers,
        }
    )


def _sample_clean_serve_json() -> str:
    return json.dumps(
        {
            "TCP": {
                "443": {"HTTPS": True},
                "8443": {"HTTPS": True},
            },
            "Web": {
                "win-node.example.test:443": {
                    "Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}
                },
                "win-node.example.test:8443": {
                    "Handlers": {"/": {"Proxy": "http://127.0.0.1:8775"}}
                },
            },
        }
    )


class TestTailscaleCliDiscovery(unittest.TestCase):
    def test_find_cli_from_path_first(self):
        found = tailscale_auto.find_tailscale_cli(
            which_fn=lambda name: "/custom/bin/tailscale" if name == "tailscale" else None,
            is_file_fn=lambda _p: False,
        )
        self.assertEqual(found, "/custom/bin/tailscale")

    def test_find_cli_windows_program_files_and_local_appdata(self):
        pf_path = r"C:\Program Files\Tailscale\tailscale.exe"
        found_pf = tailscale_auto.find_tailscale_cli(
            env={"LOCALAPPDATA": r"C:\Users\demo\AppData\Local"},
            platform_name="nt",
            which_fn=lambda _name: None,
            is_file_fn=lambda p: str(p) == pf_path,
        )
        self.assertEqual(found_pf, pf_path)

        local_path = os.path.join(r"C:\Users\demo\AppData\Local", "Tailscale", "tailscale.exe")
        found_local = tailscale_auto.find_tailscale_cli(
            env={"LOCALAPPDATA": r"C:\Users\demo\AppData\Local"},
            platform_name="nt",
            which_fn=lambda _name: None,
            is_file_fn=lambda p: str(p) == local_path,
        )
        self.assertEqual(found_local, local_path)

    def test_find_cli_posix_fallback_and_absent(self):
        found_linux = tailscale_auto.find_tailscale_cli(
            env={},
            platform_name="posix",
            which_fn=lambda _name: None,
            is_file_fn=lambda p: p.as_posix() == "/usr/bin/tailscale",
        )
        self.assertEqual(found_linux, "/usr/bin/tailscale")

        missing = tailscale_auto.find_tailscale_cli(
            env={},
            platform_name="posix",
            which_fn=lambda _name: None,
            is_file_fn=lambda _p: False,
        )
        self.assertIsNone(missing)


class TestTailscaleStatusInspection(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v36-p1b-ts-status-"))
        tailscale_auto.clear_runtime_trusted_hosts_cache()

    def tearDown(self):
        tailscale_auto.clear_runtime_trusted_hosts_cache()
        _cleanup_dir(self.tmp)

    def test_not_installed_via_missing_cli_and_file_not_found_runner(self):
        with mock.patch.object(tailscale_auto, "find_tailscale_cli", return_value=None):
            st = tailscale_auto.inspect_tailscale_status(self.tmp)

        self.assertFalse(st["installed"])
        self.assertFalse(st["running"])
        self.assertFalse(st["logged_in"])
        self.assertFalse(st["needs_approval"])
        self.assertEqual(st["backend_state"], "NotInstalled")
        self.assertEqual(st["self_fqdn"], "")
        self.assertEqual(st["peers"], [])
        self.assertEqual(st["download_url"], "https://tailscale.com/download")
        self.assertEqual(st["setup_steps"][0]["key"], "install")
        self.assertEqual(st["setup_steps"][0]["status"], "current")
        self.assertIn("https://tailscale.com/download", st["setup_steps"][0]["description"])
        self.assertEqual(st["setup_steps"][0]["url"], "https://tailscale.com/download")

        def _missing_runner(_args, timeout=5.0):
            raise FileNotFoundError("tailscale binary missing")

        st2 = tailscale_auto.inspect_tailscale_status(self.tmp, runner=_missing_runner)
        self.assertFalse(st2["installed"])
        self.assertEqual(st2["backend_state"], "NotInstalled")

    def test_needs_login_state(self):
        payload = json.dumps({"BackendState": "NeedsLogin", "Self": {"TailscaleIPs": []}})
        st = tailscale_auto.inspect_tailscale_status(
            self.tmp,
            runner=lambda _args, timeout=5.0: (0, payload, ""),
        )
        self.assertTrue(st["installed"])
        self.assertFalse(st["running"])
        self.assertFalse(st["logged_in"])
        self.assertTrue(st["needs_approval"])
        self.assertTrue(st["needs_login"])
        self.assertFalse(st["needs_machine_auth"])
        self.assertEqual(st["backend_state"], "NeedsLogin")
        self.assertEqual(st["setup_steps"][0]["status"], "done")
        self.assertEqual(st["setup_steps"][1]["status"], "current")
        self.assertFalse(st["ready_for_auto_setup"])

    def test_needs_machine_auth_state(self):
        payload = json.dumps({"BackendState": "NeedsMachineAuth", "Self": {"TailscaleIPs": []}})
        st = tailscale_auto.inspect_tailscale_status(
            self.tmp,
            runner=lambda _args, timeout=5.0: subprocess.CompletedProcess(_args, 0, payload, ""),
        )
        self.assertTrue(st["installed"])
        self.assertFalse(st["running"])
        self.assertFalse(st["logged_in"])
        self.assertTrue(st["needs_approval"])
        self.assertTrue(st["needs_machine_auth"])
        self.assertFalse(st["needs_login"])
        self.assertEqual(st["backend_state"], "NeedsMachineAuth")
        self.assertEqual(st["setup_steps"][0]["status"], "done")
        self.assertEqual(st["setup_steps"][1]["status"], "done")
        self.assertEqual(st["setup_steps"][2]["key"], "approve")
        self.assertEqual(st["setup_steps"][2]["status"], "current")
        self.assertFalse(st["ready_for_auto_setup"])

    def test_stopped_daemon_fallback_and_running_online_parsing(self):
        st_stopped = tailscale_auto.inspect_tailscale_status(
            self.tmp,
            runner=lambda _args: (1, "", "failed to connect to local tailscaled"),
        )
        self.assertTrue(st_stopped["installed"])
        self.assertFalse(st_stopped["running"])
        self.assertFalse(st_stopped["logged_in"])
        self.assertEqual(st_stopped["backend_state"], "Stopped")

        raw = _sample_running_status_json()
        st = tailscale_auto.inspect_tailscale_status(
            self.tmp,
            runner=lambda _args, timeout=5.0: (0, raw, ""),
        )
        self.assertTrue(st["installed"])
        self.assertTrue(st["running"])
        self.assertTrue(st["logged_in"])
        self.assertFalse(st["needs_approval"])
        self.assertEqual(st["backend_state"], "Running")
        self.assertEqual(st["self_fqdn"], "win-node.example.test")
        self.assertEqual(st["self_ips"], ["100.64.0.10", "2001:db8::10"])
        self.assertEqual(st["tailnet_name"], "example.test")
        self.assertNotIn("@", st["tailnet_name"])
        self.assertEqual(st["online_peer_count"], 1)
        self.assertEqual(st["total_peer_count"], 2)
        self.assertEqual(len(st["peers"]), 1)
        self.assertEqual(
            st["peers"][0],
            {
                "hostname": "avalon-demo-linux",
                "dns_name": "linux-node.example.test",
                "ips": ["100.64.0.20", "2001:db8::20"],
                "ipv4": "100.64.0.20",
                "online": True,
                "os": "linux",
            },
        )
        self.assertTrue(st["ready_for_auto_setup"])
        self.assertEqual(st["setup_steps"][3]["status"], "current")


class TestFunnelBreakerAndAutoServe(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v36-p1b-ts-serve-"))
        tailscale_auto.clear_runtime_trusted_hosts_cache()

    def tearDown(self):
        tailscale_auto.clear_runtime_trusted_hosts_cache()
        _cleanup_dir(self.tmp)

    def test_inspect_serve_status_detects_all_allow_funnel_shapes(self):
        # Empty / clean serve
        clean = tailscale_auto.inspect_serve_status(runner=lambda _a: (0, "{}", ""))
        self.assertTrue(clean["ok"])
        self.assertFalse(clean["allow_funnel"])
        self.assertFalse(clean["funnel_blocked"])
        self.assertEqual(clean["funnel_entries"], [])

        # Explicitly false AllowFunnel entry -> safe
        false_only = json.dumps({"AllowFunnel": {"win-node.example.test:443": False}})
        res_false = tailscale_auto.inspect_serve_status(runner=lambda _a: (0, false_only, ""))
        self.assertTrue(res_false["ok"])
        self.assertFalse(res_false["allow_funnel"])
        self.assertEqual(res_false["funnel_entries"], [])

        # Top-level truthy AllowFunnel entry -> blocked
        top_true = json.dumps({"AllowFunnel": {"win-node.example.test:443": True}})
        res_true = tailscale_auto.inspect_serve_status(runner=lambda _a: (0, top_true, ""))
        self.assertTrue(res_true["ok"])
        self.assertTrue(res_true["allow_funnel"])
        self.assertTrue(res_true["funnel_blocked"])
        self.assertEqual(res_true["funnel_entries"], ["win-node.example.test:443"])

        # Nested Foreground AllowFunnel entry -> blocked
        nested_true = json.dumps(
            {
                "Foreground": {
                    "sess-abc": {
                        "AllowFunnel": {"win-node.example.test:8443": True}
                    }
                }
            }
        )
        res_nested = tailscale_auto.inspect_serve_status(runner=lambda _a: (0, nested_true, ""))
        self.assertTrue(res_nested["allow_funnel"])
        self.assertTrue(res_nested["funnel_blocked"])
        self.assertIn("Foreground.sess-abc.win-node.example.test:8443", res_nested["funnel_entries"])

        # Corrupt JSON fails closed
        res_bad = tailscale_auto.inspect_serve_status(runner=lambda _a: (0, "{bad-json", ""))
        self.assertFalse(res_bad["ok"])

    def test_ensure_tailscale_serve_success_writes_atomic_private_runtime_network(self):
        recorded_cmds: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 8.0):
            recorded_cmds.append(list(args))
            sub = args[1:]
            if sub == ["status", "--json"]:
                return (0, _sample_running_status_json(), "")
            if sub == ["serve", "status", "--json"]:
                return (0, _sample_clean_serve_json(), "")
            if sub[:2] == ["serve", "--bg"]:
                return (0, "", "")
            raise AssertionError(f"Unexpected command: {args}")

        with mock.patch.object(
            tailscale_auto, "atomic_write_text", wraps=tailscale_auto.atomic_write_text
        ) as spy_write:
            res = tailscale_auto.ensure_tailscale_serve(
                self.tmp,
                relay_port=8765,
                mcp_port=8775,
                apply=True,
                runner=fake_runner,
            )

        self.assertTrue(res["ok"])
        self.assertFalse(res["funnel_blocked"])
        self.assertTrue(res["applied"])
        self.assertIs(res["allow_funnel"], False)
        self.assertEqual(res["tailscale_fqdn"], "win-node.example.test")
        self.assertEqual(res["relay_https_url"], "https://win-node.example.test")
        self.assertEqual(res["mcp_https_url"], "https://win-node.example.test:8443/mcp")

        # Verify exact commands executed and ZERO funnel commands
        subs = [cmd[1:] for cmd in recorded_cmds]
        self.assertEqual(
            subs,
            [
                ["status", "--json"],
                ["serve", "status", "--json"],
                ["serve", "--bg", "--https=443", "http://127.0.0.1:8765"],
                ["serve", "--bg", "--https=8443", "http://127.0.0.1:8775"],
                ["serve", "status", "--json"],
            ],
        )
        for cmd in recorded_cmds:
            for tok in cmd[1:]:
                self.assertNotIn("funnel", tok.lower())

        # Verify atomic write called with private mode 0o600
        self.assertEqual(spy_write.call_count, 1)
        self.assertEqual(spy_write.call_args.kwargs.get("mode"), 0o600)

        runtime_path = self.tmp / "runtime-network.json"
        self.assertTrue(runtime_path.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(runtime_path.stat().st_mode), 0o600)

        written = json.loads(runtime_path.read_text(encoding="utf-8"))
        self.assertEqual(written["tailscale_fqdn"], "win-node.example.test")
        self.assertEqual(written["tailscale_ip"], "100.64.0.10")
        self.assertEqual(written["tailscale_ips"], ["100.64.0.10", "2001:db8::10"])
        self.assertEqual(written["relay_https_url"], "https://win-node.example.test")
        self.assertEqual(written["mcp_https_url"], "https://win-node.example.test:8443/mcp")
        self.assertIs(written["allow_funnel"], False)
        self.assertTrue(written["updated_at"])

        # Subsequent status check marks step 4 done
        st_after = tailscale_auto.inspect_tailscale_status(self.tmp, runner=fake_runner)
        self.assertEqual(st_after["setup_steps"][3]["status"], "done")

    def test_ensure_tailscale_serve_dry_run_does_not_mutate_or_write_file(self):
        recorded_cmds: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 8.0):
            recorded_cmds.append(list(args))
            if args[1:] == ["status", "--json"]:
                return (0, _sample_running_status_json(), "")
            if args[1:] == ["serve", "status", "--json"]:
                return (0, "{}", "")
            raise AssertionError(f"Dry-run must not run mutating command: {args}")

        res = tailscale_auto.ensure_tailscale_serve(self.tmp, apply=False, runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertFalse(res["applied"])
        self.assertTrue(res["dry_run"])
        self.assertFalse((self.tmp / "runtime-network.json").exists())
        self.assertEqual(len(recorded_cmds), 2)

    def test_allow_funnel_true_triggers_hard_circuit_breaker_and_writes_nothing(self):
        recorded_cmds: list[list[str]] = []
        funnel_serve_json = json.dumps(
            {
                "AllowFunnel": {"win-node.example.test:443": True},
                "TCP": {"443": {"HTTPS": True}},
            }
        )

        def fake_runner(args: list[str], timeout: float = 8.0):
            recorded_cmds.append(list(args))
            sub = args[1:]
            if sub == ["status", "--json"]:
                return (0, _sample_running_status_json(), "")
            if sub == ["serve", "status", "--json"]:
                return (0, funnel_serve_json, "")
            raise AssertionError(f"Funnel circuit breaker MUST NOT run serve command: {args}")

        res = tailscale_auto.ensure_tailscale_serve(self.tmp, apply=True, runner=fake_runner)
        self.assertFalse(res["ok"])
        self.assertTrue(res["funnel_blocked"])
        self.assertFalse(res["applied"])
        self.assertIn("Funnel", res["error"])
        self.assertIn("win-node.example.test:443", res["funnel_entries"])
        self.assertEqual(len(recorded_cmds), 2)
        self.assertFalse((self.tmp / "runtime-network.json").exists())

    def test_allow_funnel_post_flight_circuit_breaker_blocks_writing_runtime_network(self):
        serve_status_calls = 0

        def fake_runner(args: list[str], timeout: float = 8.0):
            nonlocal serve_status_calls
            sub = args[1:]
            if sub == ["status", "--json"]:
                return (0, _sample_running_status_json(), "")
            if sub == ["serve", "status", "--json"]:
                serve_status_calls += 1
                if serve_status_calls == 1:
                    return (0, "{}", "")
                # Simulate race where Funnel was enabled concurrently before post-flight check
                return (0, json.dumps({"AllowFunnel": {"win-node.example.test:8443": True}}), "")
            if sub[:2] == ["serve", "--bg"]:
                return (0, "", "")
            raise AssertionError(f"Unexpected command: {args}")

        res = tailscale_auto.ensure_tailscale_serve(self.tmp, apply=True, runner=fake_runner)
        self.assertFalse(res["ok"])
        self.assertTrue(res["funnel_blocked"])
        self.assertFalse(res["applied"])
        self.assertFalse((self.tmp / "runtime-network.json").exists())

    def test_runner_physically_rejects_any_funnel_command(self):
        with self.assertRaises(ValueError):
            tailscale_auto._invoke_runner(lambda _a: (0, "", ""), ["tailscale", "funnel", "443"])
        with self.assertRaises(ValueError):
            tailscale_auto._invoke_runner(lambda _a: (0, "", ""), ["tailscale", "serve", "--funnel=on"])

    def test_ensure_tailscale_serve_refuses_when_needs_machine_auth_or_serve_status_error(self):
        auth_json = json.dumps({"BackendState": "NeedsMachineAuth", "Self": {"TailscaleIPs": []}})
        res_auth = tailscale_auto.ensure_tailscale_serve(
            self.tmp,
            apply=True,
            runner=lambda _a, timeout=8.0: (0, auth_json, ""),
        )
        self.assertFalse(res_auth["ok"])
        self.assertFalse(res_auth["funnel_blocked"])
        self.assertFalse(res_auth["applied"])
        self.assertFalse((self.tmp / "runtime-network.json").exists())

        def failing_serve_status(args: list[str], timeout: float = 8.0):
            if args[1:] == ["status", "--json"]:
                return (0, _sample_running_status_json(), "")
            if args[1:] == ["serve", "status", "--json"]:
                return (1, "", "permission denied")
            raise AssertionError(f"Fail-closed must not execute {args}")

        res_err = tailscale_auto.ensure_tailscale_serve(self.tmp, apply=True, runner=failing_serve_status)
        self.assertFalse(res_err["ok"])
        self.assertFalse(res_err["applied"])
        self.assertFalse((self.tmp / "runtime-network.json").exists())


class TestHotReloadTrustedHostsAndAntiDnsRebinding(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v36-p1b-ts-hosts-"))
        tailscale_auto.clear_runtime_trusted_hosts_cache()

    def tearDown(self):
        tailscale_auto.clear_runtime_trusted_hosts_cache()
        _cleanup_dir(self.tmp)

    def _write_runtime(self, payload: dict, *, bump_mtime_ns: int | None = None) -> Path:
        path = self.tmp / "runtime-network.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        if bump_mtime_ns is not None:
            st = path.stat()
            os.utime(path, ns=(st.st_atime_ns, bump_mtime_ns))
        return path

    def test_hot_reload_mtime_and_size_cache_hit_and_refresh(self):
        # Missing file returns empty frozenset
        self.assertEqual(tailscale_auto.load_runtime_trusted_hosts(self.tmp), frozenset())

        path = self._write_runtime(
            {"tailscale_fqdn": "node-a.example.test", "allow_funnel": False}
        )
        initial_mtime_ns = path.stat().st_mtime_ns

        read_count = 0
        orig_read_text = Path.read_text

        def counting_read_text(p_self: Path, *args, **kwargs):
            nonlocal read_count
            if p_self.name == "runtime-network.json":
                read_count += 1
            return orig_read_text(p_self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", autospec=True, side_effect=counting_read_text):
            h1 = tailscale_auto.load_runtime_trusted_hosts(self.tmp)
            h2 = tailscale_auto.load_runtime_trusted_hosts(self.tmp)
            self.assertEqual(h1, frozenset({"node-a.example.test"}))
            self.assertEqual(h2, frozenset({"node-a.example.test"}))
            self.assertEqual(read_count, 1, "Unchanged (mtime_ns, size) must serve from cache")

            # Same-length FQDN + explicit mtime_ns bump -> must invalidate and reload!
            self._write_runtime(
                {"tailscale_fqdn": "node-b.example.test", "allow_funnel": False},
                bump_mtime_ns=initial_mtime_ns + 5_000_000,
            )
            h3 = tailscale_auto.load_runtime_trusted_hosts(self.tmp)
            self.assertEqual(h3, frozenset({"node-b.example.test"}))
            self.assertEqual(read_count, 2)

            # Different size change -> must invalidate and reload!
            self._write_runtime(
                {"tailscale_fqdn": "longer-node-c.example.test", "allow_funnel": False},
                bump_mtime_ns=initial_mtime_ns + 5_000_000,
            )
            h4 = tailscale_auto.load_runtime_trusted_hosts(self.tmp)
            self.assertEqual(h4, frozenset({"longer-node-c.example.test"}))
            self.assertEqual(read_count, 3)

        # File deletion invalidates cache immediately
        path.unlink()
        self.assertEqual(tailscale_auto.load_runtime_trusted_hosts(self.tmp), frozenset())

    def test_load_runtime_trusted_hosts_rejects_corrupt_oversized_and_symlink(self):
        path = self.tmp / "runtime-network.json"
        path.write_text("{corrupt-json", encoding="utf-8")
        self.assertEqual(tailscale_auto.load_runtime_trusted_hosts(self.tmp), frozenset())

        path.write_text("[" + json.dumps({"tailscale_fqdn": "a.example.test", "allow_funnel": False}) + "]", encoding="utf-8")
        tailscale_auto.clear_runtime_trusted_hosts_cache()
        self.assertEqual(tailscale_auto.load_runtime_trusted_hosts(self.tmp), frozenset())

        # Oversized file (>64 KiB) fails closed
        path.write_text(
            json.dumps({"tailscale_fqdn": "a.example.test", "allow_funnel": False, "pad": "x" * 70000}),
            encoding="utf-8",
        )
        tailscale_auto.clear_runtime_trusted_hosts_cache()
        self.assertEqual(tailscale_auto.load_runtime_trusted_hosts(self.tmp), frozenset())

        # Symlink rejected via os.lstat mode check
        fake_symlink_stat = types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_mtime_ns=123, st_size=64)
        with mock.patch("os.lstat", return_value=fake_symlink_stat):
            self.assertEqual(tailscale_auto.load_runtime_trusted_hosts(self.tmp), frozenset())

    def test_load_runtime_trusted_hosts_rejects_funnel_and_malicious_fqdns(self):
        # allow_funnel must be strictly boolean False
        for bad_funnel in (True, None, 0, "", "false", "False"):
            self._write_runtime(
                {"tailscale_fqdn": "win-node.example.test", "allow_funnel": bad_funnel}
            )
            tailscale_auto.clear_runtime_trusted_hosts_cache()
            self.assertEqual(
                tailscale_auto.load_runtime_trusted_hosts(self.tmp),
                frozenset(),
                f"allow_funnel={bad_funnel!r} must fail closed",
            )

        # Missing allow_funnel key must fail closed
        self._write_runtime({"tailscale_fqdn": "win-node.example.test"})
        tailscale_auto.clear_runtime_trusted_hosts_cache()
        self.assertEqual(tailscale_auto.load_runtime_trusted_hosts(self.tmp), frozenset())

        # Invalid FQDNs must fail closed
        invalid_fqdns = [
            "",
            "*",
            "*.example.test",
            "node.*.example.test",
            "node.example.test/evil",
            "node.example.test\\evil",
            "node.example.test:443",
            "NODE.example.test",
            "node.example.test.",
            ".example.test",
            "node..example.test",
            "-node.example.test",
            "node-.example.test",
            "localhost",
            "127.0.0.1",
            "100.64.0.10",
            "user@node.example.test",
            "node.example.test?a=1",
            "node.example.test#frag",
            "node .example.test",
        ]
        for bad_fqdn in invalid_fqdns:
            self._write_runtime({"tailscale_fqdn": bad_fqdn, "allow_funnel": False})
            tailscale_auto.clear_runtime_trusted_hosts_cache()
            self.assertEqual(
                tailscale_auto.load_runtime_trusted_hosts(self.tmp),
                frozenset(),
                f"FQDN {bad_fqdn!r} must be rejected",
            )

    def test_is_trusted_loopback_proxy_host_enforces_loopback_only_anti_dns_rebinding(self):
        self._write_runtime(
            {"tailscale_fqdn": "win-node.example.test", "allow_funnel": False}
        )

        # Loopback client_ip + exact FQDN (with optional port / case-insensitive Host header) -> ALLOWED
        self.assertTrue(
            tailscale_auto.is_trusted_loopback_proxy_host(
                self.tmp, "win-node.example.test", "127.0.0.1"
            )
        )
        self.assertTrue(
            tailscale_auto.is_trusted_loopback_proxy_host(
                self.tmp, "win-node.example.test:443", "127.0.0.1"
            )
        )
        self.assertTrue(
            tailscale_auto.is_trusted_loopback_proxy_host(
                self.tmp, "WIN-NODE.example.test:8443", "::1"
            )
        )
        self.assertTrue(
            tailscale_auto.is_trusted_loopback_proxy_host(
                self.tmp, "win-node.example.test", "::ffff:127.0.0.1"
            )
        )

        # Non-loopback client IPs -> STRICTLY REJECTED (DNS Rebinding protection)
        for non_loopback_ip in (
            "100.64.0.10",
            "100.64.0.20",
            "192.168.1.15",
            "10.0.0.2",
            "172.16.0.5",
            "8.8.8.8",
            "0.0.0.0",
            "2001:db8::10",
            "localhost",
            "",
            "not-an-ip",
        ):
            self.assertFalse(
                tailscale_auto.is_trusted_loopback_proxy_host(
                    self.tmp, "win-node.example.test", non_loopback_ip
                ),
                f"Non-loopback client_ip={non_loopback_ip!r} must be rejected",
            )

        # Malformed or untrusted Host headers -> REJECTED even from 127.0.0.1
        for bad_host in (
            "other-node.example.test",
            "*.example.test",
            "win-node.example.test:0",
            "win-node.example.test:70000",
            "win-node.example.test:",
            "user@win-node.example.test",
            "win-node.example.test/api",
            "",
        ):
            self.assertFalse(
                tailscale_auto.is_trusted_loopback_proxy_host(self.tmp, bad_host, "127.0.0.1"),
                f"Host {bad_host!r} must be rejected",
            )


class TestTailscalePeerDiscoverySSRF(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v36-p1b-ts-disc-"))

    def tearDown(self):
        _cleanup_dir(self.tmp)

    def test_cgnat_range_validation_and_ssrf_blocking(self):
        # Boundary verification for 100.64.0.0/10
        self.assertTrue(tailscale_auto.is_tailscale_cgnat_ipv4("100.64.0.1"))
        self.assertTrue(tailscale_auto.is_tailscale_cgnat_ipv4("100.64.0.20"))
        self.assertTrue(tailscale_auto.is_tailscale_cgnat_ipv4("100.127.255.254"))

        for bad_ip in (
            "100.64.0.0",       # network addr
            "100.127.255.255",  # broadcast addr
            "100.63.255.255",   # below /10
            "100.128.0.0",      # above /10
            "127.0.0.1",
            "169.254.169.254",  # cloud metadata SSRF target
            "192.168.1.10",
            "10.0.0.1",
            "8.8.8.8",
            "2001:db8::20",
            "linux-node.example.test",
            "",
        ):
            self.assertFalse(tailscale_auto.is_tailscale_cgnat_ipv4(bad_ip), f"{bad_ip} must be rejected")

        # _default_probe_peer_healthz rejects non-CGNAT URL before creating any HTTPConnection
        with mock.patch("http.client.HTTPConnection") as mock_conn:
            self.assertIsNone(
                tailscale_auto._default_probe_peer_healthz("http://169.254.169.254:8768/peer/healthz", 0.5)
            )
            self.assertIsNone(
                tailscale_auto._default_probe_peer_healthz("http://127.0.0.1:8768/peer/healthz", 0.5)
            )
            self.assertIsNone(
                tailscale_auto._default_probe_peer_healthz("http://192.168.1.5:8768/peer/healthz", 0.5)
            )
            self.assertIsNone(
                tailscale_auto._default_probe_peer_healthz("http://8.8.8.8:8768/peer/healthz", 0.5)
            )
            self.assertEqual(mock_conn.call_count, 0)

    def test_discover_peers_probes_only_cgnat_ips_concurrently_and_skips_self_and_offline(self):
        status_json = _sample_running_status_json(
            self_ips=["100.64.0.10"],
            peers={
                "p-avalon-1": {
                    "HostName": "avalon-demo-linux",
                    "DNSName": "linux-node.example.test.",
                    "TailscaleIPs": ["2001:db8::20", "100.64.0.20"],
                    "Online": True,
                    "OS": "linux",
                },
                "p-avalon-2": {
                    "HostName": "mac-studio",
                    "DNSName": "mac-studio.example.test.",
                    "TailscaleIPs": ["100.64.0.40"],
                    "Online": True,
                    "OS": "macos",
                },
                "p-non-avalon": {
                    "HostName": "iphone",
                    "DNSName": "iphone.example.test.",
                    "TailscaleIPs": ["100.64.0.50"],
                    "Online": True,
                    "OS": "ios",
                },
                "p-ssrf-loopback": {
                    "HostName": "ssrf-loopback",
                    "DNSName": "ssrf-loopback.example.test.",
                    "TailscaleIPs": ["127.0.0.1", "169.254.169.254", "192.168.1.1", "8.8.8.8"],
                    "Online": True,
                    "OS": "linux",
                },
                "p-self-dup": {
                    "HostName": "self-dup",
                    "DNSName": "win-node.example.test.",
                    "TailscaleIPs": ["100.64.0.10"],
                    "Online": True,
                    "OS": "windows",
                },
                "p-offline": {
                    "HostName": "offline-node",
                    "DNSName": "offline-node.example.test.",
                    "TailscaleIPs": ["100.64.0.30"],
                    "Online": False,
                    "OS": "linux",
                },
            },
        )

        probed_urls: list[str] = []

        def fake_probe(url: str, timeout: float):
            probed_urls.append(url)
            time.sleep(0.05)
            if "100.64.0.20" in url:
                return {
                    "ok": True,
                    "service": "avalon-peer-endpoint",
                    "node_id": "node-demo-linux",
                    "ed25519_pub": "aa" * 32,
                    "peer_port": 8768,
                    "pair_open": True,
                    "version": 1,
                }
            if "100.64.0.40" in url:
                return {
                    "ok": True,
                    "service": "avalon-peer-endpoint",
                    "node_id": "node-mac-studio",
                    "ed25519_pub": "bb" * 32,
                    "peer_port": 8768,
                    "pair_open": False,
                    "version": 1,
                }
            return None

        t0 = time.monotonic()
        peers = tailscale_auto.discover_tailscale_avalon_peers(
            self.tmp,
            peer_port=8768,
            timeout=0.8,
            runner=lambda _a, timeout=2.0: (0, status_json, ""),
            probe_fn=fake_probe,
        )
        elapsed = time.monotonic() - t0

        # Probed ONLY the 3 valid online non-self 100.64.0.0/10 IPs
        self.assertEqual(
            set(probed_urls),
            {
                "http://100.64.0.20:8768/peer/healthz",
                "http://100.64.0.40:8768/peer/healthz",
                "http://100.64.0.50:8768/peer/healthz",
            },
        )
        # Concurrent probing finishes significantly faster than sequential 3 * 0.05s = 0.15s
        self.assertLess(elapsed, 0.35)
        self.assertEqual(len(peers), 2)
        by_ip = {item["ip"]: item for item in peers}
        self.assertEqual(by_ip["100.64.0.20"]["node_id"], "node-demo-linux")
        self.assertEqual(by_ip["100.64.0.20"]["hostname"], "avalon-demo-linux")
        self.assertTrue(by_ip["100.64.0.20"]["pair_open"])
        self.assertEqual(by_ip["100.64.0.40"]["node_id"], "node-mac-studio")
        self.assertEqual(by_ip["100.64.0.40"]["os"], "macos")


class TestTailscaleHttpDispatcher(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v36-p1b-ts-http-"))
        tailscale_auto.clear_runtime_trusted_hosts_cache()
        self.published_events: list[tuple[str, dict, bool]] = []
        self.server = types.SimpleNamespace(
            state=self.tmp,
            worker_only=False,
            server_port=8765,
            peer_server=types.SimpleNamespace(server_port=8768),
            store=types.SimpleNamespace(
                owner_id="owner",
                check_access=lambda actor: None,
            ),
            event_bus=types.SimpleNamespace(
                publish=lambda topic, payload, owner_only=False: self.published_events.append(
                    (topic, payload, owner_only)
                )
            ),
        )

    def tearDown(self):
        tailscale_auto.clear_runtime_trusted_hosts_cache()
        _cleanup_dir(self.tmp)

    def test_non_owner_and_worker_only_receive_403(self):
        for bad_actor in ("codex", "collaborator", "saber", ""):
            for method, path in (
                ("GET", "/api/tailscale/status"),
                ("POST", "/api/tailscale/auto-setup"),
                ("POST", "/api/tailscale/discover-peers"),
            ):
                with self.assertRaises(Fault) as ctx:
                    tailscale_auto.handle_tailscale_http(self.server, bad_actor, method, path, {})
                self.assertEqual(ctx.exception.status, 403)

        self.server.worker_only = True
        with self.assertRaises(Fault) as ctx:
            tailscale_auto.handle_tailscale_http(self.server, "owner", "GET", "/api/tailscale/status", {})
        self.assertEqual(ctx.exception.status, 403)

    def test_http_endpoints_status_auto_setup_and_discover_peers(self):
        def fake_runner(args: list[str], timeout: float = 8.0):
            sub = args[1:]
            if sub == ["status", "--json"]:
                return (0, _sample_running_status_json(), "")
            if sub == ["serve", "status", "--json"]:
                return (0, _sample_clean_serve_json(), "")
            if sub[:2] == ["serve", "--bg"]:
                return (0, "", "")
            raise AssertionError(f"Unexpected command: {args}")

        # 1. GET /api/tailscale/status
        st_res = tailscale_auto.handle_tailscale_http(
            self.server, "owner", "GET", "/api/tailscale/status", {}, runner=fake_runner
        )
        self.assertTrue(st_res["ok"])
        self.assertEqual(st_res["self_fqdn"], "win-node.example.test")
        self.assertFalse(st_res["funnel_blocked"])
        self.assertIsNotNone(st_res["serve"])

        # 2. POST /api/tailscale/auto-setup
        setup_res = tailscale_auto.handle_tailscale_http(
            self.server,
            "owner",
            "POST",
            "/api/tailscale/auto-setup",
            {"relay_port": 8765, "mcp_port": 8775, "apply": True},
            runner=fake_runner,
        )
        self.assertTrue(setup_res["ok"])
        self.assertTrue(setup_res["applied"])
        self.assertTrue((self.tmp / "runtime-network.json").is_file())
        self.assertEqual(len(self.published_events), 1)
        self.assertEqual(self.published_events[0][0], "nodes.updated")
        self.assertTrue(self.published_events[0][2])

        # 3. POST /api/tailscale/discover-peers
        disc_res = tailscale_auto.handle_tailscale_http(
            self.server,
            "owner",
            "POST",
            "/api/tailscale/discover-peers",
            {"peer_port": 8768, "timeout": 0.5},
            runner=fake_runner,
            probe_fn=lambda url, timeout: {"ok": True, "node_id": "node-demo-linux", "peer_port": 8768}
            if "100.64.0.20" in url
            else None,
        )
        self.assertTrue(disc_res["ok"])
        self.assertEqual(disc_res["count"], 1)
        self.assertEqual(disc_res["peers"][0]["node_id"], "node-demo-linux")

        # 4. Method / route / argument validation
        with self.assertRaises(Fault) as ctx405_a:
            tailscale_auto.handle_tailscale_http(self.server, "owner", "GET", "/api/tailscale/auto-setup", {})
        self.assertEqual(ctx405_a.exception.status, 405)

        with self.assertRaises(Fault) as ctx405_b:
            tailscale_auto.handle_tailscale_http(self.server, "owner", "GET", "/api/tailscale/discover-peers", {})
        self.assertEqual(ctx405_b.exception.status, 405)

        with self.assertRaises(Fault) as ctx404:
            tailscale_auto.handle_tailscale_http(self.server, "owner", "GET", "/api/tailscale/unknown", {})
        self.assertEqual(ctx404.exception.status, 404)

        with self.assertRaises(Fault) as ctx400:
            tailscale_auto.handle_tailscale_http(
                self.server, "owner", "POST", "/api/tailscale/auto-setup", {"relay_port": 99999}
            )
        self.assertEqual(ctx400.exception.status, 400)

    def test_http_auto_setup_returns_funnel_blocked_without_event_or_file(self):
        funnel_json = json.dumps({"AllowFunnel": {"win-node.example.test:443": True}})

        def funnel_runner(args: list[str], timeout: float = 8.0):
            if args[1:] == ["status", "--json"]:
                return (0, _sample_running_status_json(), "")
            if args[1:] == ["serve", "status", "--json"]:
                return (0, funnel_json, "")
            raise AssertionError(f"Funnel active must block {args}")

        st_res = tailscale_auto.handle_tailscale_http(
            self.server, "owner", "GET", "/api/tailscale/status", {}, runner=funnel_runner
        )
        self.assertTrue(st_res["ok"])
        self.assertTrue(st_res["allow_funnel"])
        self.assertTrue(st_res["funnel_blocked"])

        setup_res = tailscale_auto.handle_tailscale_http(
            self.server, "owner", "POST", "/api/tailscale/auto-setup", {}, runner=funnel_runner
        )
        self.assertFalse(setup_res["ok"])
        self.assertTrue(setup_res["funnel_blocked"])
        self.assertEqual(len(self.published_events), 0)
        self.assertFalse((self.tmp / "runtime-network.json").exists())


if __name__ == "__main__":
    unittest.main()
