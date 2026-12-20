"""Wave A regression tests for Tauri v2 desktop hardening, desktop/dist audit, and Windows test gates."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest

from desktop import avalon_native
from tests import test_asset_whitelist

REPO_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = REPO_ROOT / "desktop"
TAURI_DIR = DESKTOP_DIR / "src-tauri"
EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")


def _check_balanced_delimiters(source: str) -> tuple[int, int, int]:
    """Quick lexical balance check for Rust source (ignoring line comments and string/char literals)."""
    braces = parens = brackets = 0
    i = 0
    n = len(source)
    in_line_comment = False
    in_block_comment = 0
    in_string = False
    raw_hashes: int | None = None

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment > 0:
            if ch == "/" and nxt == "*":
                in_block_comment += 1
                i += 2
                continue
            if ch == "*" and nxt == "/":
                in_block_comment -= 1
                i += 2
                continue
            i += 1
            continue

        if raw_hashes is not None:
            if ch == '"':
                hashes = 0
                j = i + 1
                while j < n and source[j] == "#" and hashes < raw_hashes:
                    hashes += 1
                    j += 1
                if hashes == raw_hashes:
                    raw_hashes = None
                    i = j
                    continue
            i += 1
            continue

        if in_string:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment += 1
            i += 2
            continue
        if ch in ("r", "b") and nxt in ("#", '"'):
            # Check raw string r#"..."# or br#"..."#
            k = i + 1
            if ch == "b" and k < n and source[k] == "r":
                k += 1
            if source[i] == "r" or (ch == "b" and k > i + 1):
                hashes = 0
                while k < n and source[k] == "#":
                    hashes += 1
                    k += 1
                if k < n and source[k] == '"':
                    raw_hashes = hashes
                    i = k + 1
                    continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == "'":
            # Skip char literal like '\n' or 'a', but NOT lifetimes like 'a or '_
            if i + 2 < n and source[i + 1] == "\\" and source[i + 2] != "\n":
                end_q = source.find("'", i + 3)
                if end_q != -1 and end_q - i <= 8:
                    i = end_q + 1
                    continue
            elif i + 2 < n and source[i + 2] == "'" and source[i + 1] != "\n":
                i += 3
                continue
            i += 1
            continue

        if ch == "{":
            braces += 1
        elif ch == "}":
            braces -= 1
        elif ch == "(":
            parens += 1
        elif ch == ")":
            parens -= 1
        elif ch == "[":
            brackets += 1
        elif ch == "]":
            brackets -= 1
        i += 1

    return braces, parens, brackets


class TauriRelayHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.relay_rs = (TAURI_DIR / "src" / "relay.rs").read_text(encoding="utf-8")
        self.lib_rs = (TAURI_DIR / "src" / "lib.rs").read_text(encoding="utf-8")

    def test_relay_rs_balanced_delimiters_and_zero_emoji(self) -> None:
        self.assertEqual(_check_balanced_delimiters(self.relay_rs), (0, 0, 0))
        self.assertEqual(_check_balanced_delimiters(self.lib_rs), (0, 0, 0))
        self.assertIsNone(EMOJI_RE.search(self.relay_rs))
        self.assertIsNone(EMOJI_RE.search(self.lib_rs))

    def test_allowed_views_includes_team_across_rust_splash_and_gtk(self) -> None:
        self.assertIn('"team",', self.relay_rs)
        self.assertEqual(avalon_native.sanitize_view("team"), "team")
        self.assertEqual(avalon_native.sanitize_view("TEAM"), "team")
        splash_js = (DESKTOP_DIR / "dist" / "splash.js").read_text(encoding="utf-8")
        self.assertIn("'team'", splash_js)

    def test_find_repo_root_prefers_resource_dir_and_guards_cwd_in_release(self) -> None:
        self.assertIn("pub fn find_repo_root_with_resource(resource_dir: Option<&Path>)", self.relay_rs)
        self.assertIn("pub fn find_repo_root_from_candidates(", self.relay_rs)
        self.assertIn("cfg!(debug_assertions)", self.relay_rs)
        self.assertIn("#[cfg(not(debug_assertions))]", self.relay_rs)
        self.assertIn("app.path().resource_dir().ok()", self.lib_rs)
        self.assertIn("start_local_relay_service_with_resource(port, resource_dir.as_deref())", self.lib_rs)
        self.assertIn("ensure_windows_autostart_with_resource(port, resource_dir.as_deref())", self.lib_rs)
        # Verify resource_dir check appears strictly before avalon_home and cwd fallback
        res_pos = self.relay_rs.find("if let Some(res_dir) = resource_dir")
        home_pos = self.relay_rs.find("if let Some(custom) = avalon_home")
        cwd_pos = self.relay_rs.find("if allow_dev_fallback {\n        if let Some(dir) = cwd")
        self.assertGreater(res_pos, 0)
        self.assertGreater(home_pos, res_pos)
        self.assertGreater(cwd_pos, home_pos)

    def test_probe_relay_rejects_404_and_verifies_healthz_or_api_me_json(self) -> None:
        self.assertNotIn("(200..500).contains", self.relay_rs)
        self.assertIn('send_http_probe(port, "/healthz"', self.relay_rs)
        self.assertIn('send_http_probe(port, "/api/me"', self.relay_rs)
        self.assertIn("pub fn is_valid_avalon_healthz_response(", self.relay_rs)
        self.assertIn("pub fn verify_avalon_api_me_response(", self.relay_rs)
        self.assertIn("avalon-relaydesk", self.relay_rs)

        splash_js = (DESKTOP_DIR / "dist" / "splash.js").read_text(encoding="utf-8")
        self.assertNotIn("response.status < 500", splash_js)
        self.assertIn("'/healthz'", splash_js)
        self.assertIn("'avalon-relaydesk'", splash_js)

    def test_windows_job_object_graceful_stop_watchdog_and_stderr_logging(self) -> None:
        for token in (
            "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
            "0x0000_2000",
            "CreateJobObjectW",
            "SetInformationJobObject",
            "AssignProcessToJobObject",
            "TerminateJobObject",
            "CloseHandle",
            "system32_taskkill_path",
            "desktop-relay-stderr.log",
            "spawn_relay_watchdog",
            "MAX_AUTO_RESTARTS",
            "GRACEFUL_STOP_TIMEOUT_MS",
            'args(["/PID", &pid_str, "/T"])',
            'args(["/PID", &pid_str, "/T", "/F"])',
        ):
            self.assertIn(token, self.relay_rs, f"Missing expected relay.rs hardening token: {token}")
        # ADR-05 guardrail: preserve %LOCALAPPDATA%\Avalon\.relay compatibility
        self.assertIn('PathBuf::from(trimmed).join("Avalon").join(".relay")', self.relay_rs)

    @unittest.skipUnless(os.name == "nt", "Win32 kernel JobObject layout check runs on Windows")
    def test_win32_job_object_struct_layout_matches_kernel(self) -> None:
        class BasicLimit(ctypes.Structure):
            _fields_ = [
                ("per_process_user_time_limit", ctypes.c_int64),
                ("per_job_user_time_limit", ctypes.c_int64),
                ("limit_flags", ctypes.c_uint32),
                ("minimum_working_set_size", ctypes.c_size_t),
                ("maximum_working_set_size", ctypes.c_size_t),
                ("active_process_limit", ctypes.c_uint32),
                ("affinity", ctypes.c_size_t),
                ("priority_class", ctypes.c_uint32),
                ("scheduling_class", ctypes.c_uint32),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [
                ("read_operation_count", ctypes.c_uint64),
                ("write_operation_count", ctypes.c_uint64),
                ("other_operation_count", ctypes.c_uint64),
                ("read_transfer_count", ctypes.c_uint64),
                ("write_transfer_count", ctypes.c_uint64),
                ("other_transfer_count", ctypes.c_uint64),
            ]

        class ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("basic", BasicLimit),
                ("io", IoCounters),
                ("process_memory_limit", ctypes.c_size_t),
                ("job_memory_limit", ctypes.c_size_t),
                ("peak_process_memory_used", ctypes.c_size_t),
                ("peak_job_memory_used", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        handle = k32.CreateJobObjectW(None, None)
        self.assertTrue(handle, "CreateJobObjectW failed")
        try:
            ext = ExtendedLimit()
            ext.basic.limit_flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                ctypes.c_void_p(handle), 9, ctypes.byref(ext), ctypes.sizeof(ext)
            )
            self.assertNotEqual(ok, 0, f"SetInformationJobObject failed: err={ctypes.get_last_error()}")
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))


class TauriLibCapabilitiesAndDistTests(unittest.TestCase):
    def test_capabilities_narrowed_and_set_pet_hit_rect_wired(self) -> None:
        cap = json.loads((TAURI_DIR / "capabilities" / "default.json").read_text(encoding="utf-8"))
        urls = cap["remote"]["urls"]
        self.assertNotIn("http://127.0.0.1:*/*", urls)
        self.assertNotIn("http://localhost:*/*", urls)
        self.assertIn("http://127.0.0.1:8765/*", urls)
        self.assertIn("http://localhost:8765/*", urls)
        for u in urls:
            self.assertRegex(u, r"^http://(127\.0\.0\.1|localhost):87(6[5-9]|7[0-4])/\*$")
        self.assertIn("allow-set-pet-hit-rect", cap["permissions"])

        build_rs = (TAURI_DIR / "build.rs").read_text(encoding="utf-8")
        self.assertIn('"set_pet_hit_rect"', build_rs)

        lib_rs = (TAURI_DIR / "src" / "lib.rs").read_text(encoding="utf-8")
        self.assertIn("fn set_pet_hit_rect(", lib_rs)
        self.assertIn("fn compute_pet_hit_rect(", lib_rs)

    def test_island_drag_uses_single_debounced_watcher_and_raii_guard(self) -> None:
        lib_rs = (TAURI_DIR / "src" / "lib.rs").read_text(encoding="utf-8")
        self.assertIn("struct IslandDragGuard", lib_rs)
        self.assertIn("fn ensure_island_drag_watcher(", lib_rs)
        self.assertIn("try_claim_drag_watcher", lib_rs)
        # Ensure WindowEvent::Moved branch does NOT directly spawn a thread per move pixel
        moved_match = re.search(
            r"WindowEvent::Moved\(_\)\s+if\s+window\.label\(\)\s*==\s*ISLAND_LABEL\s*=>\s*\{(.*?)\n\s*WindowEvent::Resized",
            lib_rs,
            re.S,
        )
        self.assertIsNotNone(moved_match)
        self.assertNotIn("thread::spawn", moved_match.group(1))
        self.assertIn("ensure_island_drag_watcher", moved_match.group(1))

    def test_tray_menu_check_states_synced_with_windows(self) -> None:
        lib_rs = (TAURI_DIR / "src" / "lib.rs").read_text(encoding="utf-8")
        self.assertIn("struct TrayMenuHandles", lib_rs)
        self.assertIn("fn sync_tray_menu_states(app: &AppHandle)", lib_rs)
        self.assertGreaterEqual(lib_rs.count("sync_tray_menu_states("), 10)
        self.assertIn("handles.auto_minimize_island.set_checked(auto_min)", lib_rs)
        self.assertIn("handles.toggle_island.set_checked(island_visible)", lib_rs)
        self.assertIn("handles.toggle_pet.set_checked(pet_visible)", lib_rs)
        self.assertIn('handles.dock_top.set_checked(dock == "top")', lib_rs)

    def test_desktop_dist_passes_direct_csp_and_node_syntax(self) -> None:
        dist_dir = DESKTOP_DIR / "dist"
        for filename in ("index.html", "splash.css", "splash.js"):
            target = dist_dir / filename
            self.assertTrue(target.is_file(), f"Missing {target}")

        html = (dist_dir / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("style=", html)
        self.assertNotIn("status-panel", html)

        node_bin = shutil.which("node")
        if node_bin:
            for js_file in sorted(dist_dir.glob("*.js")):
                proc = subprocess.run(
                    [node_bin, "--check", str(js_file)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_windows_fragile_tests_hardened_and_v35_mascot_whitelist_ready(self) -> None:
        tier5_src = (REPO_ROOT / "tests" / "test_tier5_adversarial.py").read_text(encoding="utf-8")
        self.assertNotIn('dir="/dev/shm"', tier5_src)

        mobile_src = (REPO_ROOT / "tests" / "test_mobile_https.py").read_text(encoding="utf-8")
        self.assertIn("cryptography", mobile_src)

        self.assertEqual(len(test_asset_whitelist.V34_BASELINE_MASCOT_FILES), 9)
        self.assertEqual(len(test_asset_whitelist.V35_EXPECTED_MASCOT_FILES), 25)
        self.assertTrue(
            set(test_asset_whitelist.V34_BASELINE_MASCOT_FILES).issubset(
                set(test_asset_whitelist.V35_EXPECTED_MASCOT_FILES)
            )
        )


if __name__ == "__main__":
    unittest.main()
