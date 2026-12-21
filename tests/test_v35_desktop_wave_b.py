"""Wave B regression tests for Avalon v3.5 Tauri v2 desktop shell:
- Zero-white-frame Dynamic Island double-rAF handshake (`island_renderer_ready`) & 2500ms gated fallback
- Dynamic click-through (`set_island_ignore_cursor`) with drag-safety guard
- Symlink-safe atomic `desktop-prefs.json` persistence (quiet defaults + ADR-05 state dir)
- System tray live sync for quiet island mode and close-to-tray preference
- 1:1 IPC command bijection across `lib.rs`, `build.rs`, and `capabilities/default.json`
- Rust delimiter balance (raw + lexical), zero Emoji, and cross-platform cfg guards
- Magpie dark/light neutral splash unification, Strict-CSP, aesthetic audit, and bundle resource coverage
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

from tests import test_asset_whitelist
from tests.test_v35_desktop_wave_a import _check_balanced_delimiters

REPO_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = REPO_ROOT / "desktop"
TAURI_DIR = DESKTOP_DIR / "src-tauri"
DIST_DIR = DESKTOP_DIR / "dist"
EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")

WAVE_B_NEW_COMMANDS = (
    "island_renderer_ready",
    "get_desktop_prefs",
    "set_desktop_prefs",
    "set_island_ignore_cursor",
)


class TauriWaveBIpcAndHandshakeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lib_rs = (TAURI_DIR / "src" / "lib.rs").read_text(encoding="utf-8")
        self.relay_rs = (TAURI_DIR / "src" / "relay.rs").read_text(encoding="utf-8")
        self.build_rs = (TAURI_DIR / "build.rs").read_text(encoding="utf-8")
        self.cap = json.loads((TAURI_DIR / "capabilities" / "default.json").read_text(encoding="utf-8"))
        self.conf = json.loads((TAURI_DIR / "tauri.conf.json").read_text(encoding="utf-8"))
        self.win_conf = json.loads((TAURI_DIR / "tauri.windows.conf.json").read_text(encoding="utf-8"))

    def test_wave_b_ipc_commands_1_to_1_bijection_across_lib_build_and_capabilities(self) -> None:
        handler_match = re.search(r"tauri::generate_handler!\[(.*?)\]", self.lib_rs, re.S)
        self.assertIsNotNone(handler_match, "Missing tauri::generate_handler![] in lib.rs")
        handler_cmds = [tok.strip() for tok in handler_match.group(1).split(",") if tok.strip()]
        self.assertEqual(len(handler_cmds), len(set(handler_cmds)), "Duplicate commands in generate_handler![]")

        attr_cmds = re.findall(r"#\[tauri::command\]\s*(?:async\s+)?fn\s+([a-z0-9_]+)\s*\(", self.lib_rs)
        self.assertEqual(set(attr_cmds), set(handler_cmds), "#[tauri::command] fns must match generate_handler![]")

        build_match = re.search(r"const\s+APP_COMMANDS:\s*&\[&str\]\s*=\s*&\[(.*?)\];", self.build_rs, re.S)
        self.assertIsNotNone(build_match, "Missing APP_COMMANDS in build.rs")
        build_cmds = re.findall(r'"([a-z0-9_]+)"', build_match.group(1))
        self.assertEqual(build_cmds, handler_cmds, "build.rs APP_COMMANDS must exactly match generate_handler![]")

        perms = self.cap["permissions"]
        expected_allow = {f"allow-{cmd.replace('_', '-')}" for cmd in handler_cmds}
        actual_allow = {p for p in perms if isinstance(p, str) and p.startswith("allow-")}
        self.assertEqual(actual_allow, expected_allow, "capabilities/default.json allow-* permissions must be 1:1")

        self.assertIn("core:window:allow-set-ignore-cursor-events", perms)

        for cmd in WAVE_B_NEW_COMMANDS:
            self.assertIn(cmd, handler_cmds)
            self.assertIn(cmd, build_cmds)
            self.assertIn(f"allow-{cmd.replace('_', '-')}", perms)

    def test_zero_white_frame_handshake_removes_blind_sleep_160_and_gates_fallback(self) -> None:
        # Must eliminate blind sleep(160ms) completely from lib.rs
        self.assertNotIn("from_millis(160)", self.lib_rs)

        # Transparent overlay windows must start hidden and borderless
        win_map = {w["label"]: w for w in self.conf["app"]["windows"]}
        for label in ("dynamic-island", "saber-pet"):
            win = win_map[label]
            self.assertFalse(win["visible"], f"{label} must start hidden to avoid white flash")
            self.assertTrue(win["transparent"], f"{label} must be transparent")
            self.assertFalse(win["shadow"], f"{label} must disable OS shadow")
            self.assertFalse(win["decorations"], f"{label} must be frameless")

        # Verify handshake primitives and 2500ms gated fallback
        for token in (
            "pub const ISLAND_READY_FALLBACK_TIMEOUT_MS: u64 = 2500;",
            "pub fn should_reveal_island_on_ready(",
            "pub fn should_reveal_island_on_fallback(",
            "!quitting && show_requested && user_explicit && page_loaded && !renderer_ready",
        ):
            self.assertIn(token, self.relay_rs)

        for token in (
            "island_renderer_ready: AtomicBool",
            "island_show_requested: AtomicBool",
            "island_show_generation: AtomicU64",
            "fn reveal_island_window(",
            "fn spawn_island_ready_fallback(",
            "fn island_renderer_ready(",
            "should_reveal_island_on_ready(",
            "should_reveal_island_on_fallback(",
            "ISLAND_READY_FALLBACK_TIMEOUT_MS",
            "if already_loaded && state.is_island_renderer_ready()",
            "state.set_island_pinned(loaded_prefs.island_enabled);",
        ):
            self.assertIn(token, self.lib_rs)

        # Verify lost-wakeup race protection: arm show_requested BEFORE navigate_if_changed
        # and SeqCst double-check is_island_renderer_ready() afterwards.
        show_fn = re.search(
            r"fn show_island_window_internal\(.*?\n\}\n",
            self.lib_rs,
            re.S,
        )
        self.assertIsNotNone(show_fn)
        body = show_fn.group(0)
        arm_pos = body.find("state.set_island_show_requested(true);")
        nav_pos = body.find("navigate_if_changed(&window, &target)")
        dcheck_pos = body.find("if state.is_island_renderer_ready() {")
        self.assertGreater(arm_pos, 0)
        self.assertGreater(nav_pos, arm_pos, "show_requested must be armed before navigate_if_changed")
        self.assertGreater(dcheck_pos, nav_pos, "must double-check is_island_renderer_ready() after arming/navigating")

        # Verify persisted island_enabled syncs island_pinned in island_renderer_ready
        ready_fn = re.search(r"fn island_renderer_ready\(.*?\n\}\n", self.lib_rs, re.S)
        self.assertIsNotNone(ready_fn)
        self.assertIn("if prefs.island_enabled {\n        state.set_island_pinned(true);\n    }", ready_fn.group(0))

    def test_dynamic_click_through_command_and_drag_safety(self) -> None:
        self.assertIn("fn set_island_ignore_cursor(", self.lib_rs)
        self.assertIn("ignore: bool,", self.lib_rs)
        self.assertIn("window\n        .set_ignore_cursor_events(effective_ignore)", self.lib_rs)
        # Never lock out dragging with click-through
        self.assertIn("if state.is_island_dragging() {", self.lib_rs)
        drag_block = re.search(r"fn island_start_drag\(.*?\n\}", self.lib_rs, re.S)
        self.assertIsNotNone(drag_block)
        self.assertIn("set_ignore_cursor_events(false)", drag_block.group(0))

    def test_desktop_prefs_persistence_symlink_guard_atomic_write_and_adr05(self) -> None:
        # Quiet non-intrusive defaults & serde default support
        for token in (
            'pub const DESKTOP_PREFS_FILENAME: &str = "desktop-prefs.json";',
            "pub struct DesktopPrefs {",
            "pub island_enabled: bool,",
            "pub island_quiet_mode: bool,",
            "pub close_to_tray: bool,",
            "pub auto_launch_island_on_minimize: bool,",
            "island_enabled: false,",
            "island_quiet_mode: true,",
            "close_to_tray: true,",
            "auto_launch_island_on_minimize: true,",
            "pub struct DesktopPrefsPatch {",
            "pub fn resolve_desktop_prefs_path(",
            "pub fn load_desktop_prefs_from_path(",
            "pub fn save_desktop_prefs_to_path(",
            "fn is_symlink_path(",
            "fs::symlink_metadata(path)",
            ".create_new(true)",
            "PREFS_TMP_SEQ.fetch_add(1, Ordering::Relaxed)",
            "file.sync_all()",
            "fs::rename(&tmp, path)",
            "Permissions::from_mode(0o600)",
        ):
            self.assertIn(token, self.relay_rs, f"Missing desktop-prefs token in relay.rs: {token}")

        # ADR-05 guardrail: %LOCALAPPDATA%\Avalon\.relay remains intact
        self.assertIn('PathBuf::from(trimmed).join("Avalon").join(".relay")', self.relay_rs)
        self.assertIn('.join("Avalon")\n                        .join(".relay")', self.relay_rs)

        # Rust commands & tray menu live sync for quiet island mode and close-to-tray
        for token in (
            "fn get_desktop_prefs(",
            "fn set_desktop_prefs(",
            "fn load_desktop_prefs_for_app(",
            "fn save_desktop_prefs_for_app(",
            "fn update_desktop_prefs_internal(",
            'app.emit("avalon://desktop-prefs", prefs)',
            "window.__avalonApplyDesktopPrefs",
            '"tray_island_quiet_mode", "静默灵动岛"',
            '"tray_close_to_tray", "关闭时最小化到托盘"',
            "handles.island_quiet_mode.set_checked(prefs.island_quiet_mode)",
            "handles.close_to_tray.set_checked(prefs.close_to_tray)",
            "window.label() == MAIN_LABEL && state.close_to_tray() && !state.is_quitting()",
        ):
            self.assertIn(token, self.lib_rs, f"Missing tray/prefs token in lib.rs: {token}")

    def test_rust_delimiters_balanced_zero_emoji_and_platform_cfg_guards(self) -> None:
        for name, src in (
            ("relay.rs", self.relay_rs),
            ("lib.rs", self.lib_rs),
            ("build.rs", self.build_rs),
        ):
            # Lexical delimiter balance
            self.assertEqual(_check_balanced_delimiters(src), (0, 0, 0), f"Lexical imbalance in {name}")
            # Raw character balance (protects test_saber_native_lite.py:641-643)
            self.assertEqual(src.count("{"), src.count("}"), f"Raw brace imbalance in {name}")
            self.assertEqual(src.count("("), src.count(")"), f"Raw paren imbalance in {name}")
            self.assertEqual(src.count("["), src.count("]"), f"Raw bracket imbalance in {name}")
            # Zero emoji
            self.assertIsNone(EMOJI_RE.search(src), f"Emoji found in {name}")

        # Verify OS-specific std::os imports stay inside #[cfg(...)] blocks (never top-level)
        for name, src in (("relay.rs", self.relay_rs), ("lib.rs", self.lib_rs)):
            for line_no, line in enumerate(src.splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("use std::os::windows"):
                    self.assertNotEqual(line, stripped, f"Top-level Windows import at {name}:{line_no}")
                if stripped.startswith("use std::os::unix"):
                    self.assertNotEqual(line, stripped, f"Top-level Unix import at {name}:{line_no}")

    def test_tauri_bundle_resources_cover_v35_mascot_and_web_assets_recursively(self) -> None:
        resources = self.conf["bundle"]["resources"]
        self.assertIsInstance(resources, dict)

        # Recursive trailing-slash directory mappings preserve subdirs (including mascot/ 25 WebPs & web/v35-*.css)
        required_dir_maps = {
            "../../desk/": "desk/",
            "../../saber_agent/": "saber_agent/",
            "../../web/": "web/",
            "../../assets/brand/avalon/": "assets/brand/avalon/",
            "../../fixtures/": "fixtures/",
        }
        for src_rel, dst_rel in required_dir_maps.items():
            self.assertEqual(resources.get(src_rel), dst_rel, f"Resource map mismatch for {src_rel}")
            self.assertTrue(src_rel.endswith("/") and dst_rel.endswith("/"))
            resolved = (TAURI_DIR / src_rel).resolve()
            self.assertTrue(resolved.is_dir(), f"Bundled resource source dir missing: {resolved}")

        # Verify assets/brand/avalon/mascot/ and asset-manifest.json sit inside the mapped directory
        brand_root = (TAURI_DIR / "../../assets/brand/avalon/").resolve()
        mascot_dir = brand_root / "mascot"
        self.assertTrue((brand_root / "community-edition.json").is_file())
        self.assertFalse(list(mascot_dir.glob("*.webp")))
        self.assertTrue((brand_root / "asset-manifest.json").is_file())
        self.assertEqual(len(test_asset_whitelist.V35_EXPECTED_MASCOT_FILES), 25)
        for fname in test_asset_whitelist.V35_EXPECTED_MASCOT_FILES:
            target = (mascot_dir / fname).resolve()
            self.assertTrue(target.is_relative_to(brand_root), f"{fname} escapes bundled brand_root")

        # Verify Wave B web files reside under mapped web/ directory
        web_root = (TAURI_DIR / "../../web/").resolve()
        for expected_web_file in ("index.html", "style.css", "v35-ui.css", "v35-mascot.css", "qr-svg.js"):
            self.assertTrue((web_root / expected_web_file).resolve().is_relative_to(web_root))

        # Windows overlay bundles embedded python without polluting base Linux/dev config
        self.assertNotIn("bundled-python/", resources)
        self.assertEqual(self.win_conf["bundle"]["resources"].get("bundled-python/"), "python/")


class DesktopSplashMagpieUnificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = (DIST_DIR / "index.html").read_text(encoding="utf-8")
        self.css = (DIST_DIR / "splash.css").read_text(encoding="utf-8")
        self.js = (DIST_DIR / "splash.js").read_text(encoding="utf-8")

    def test_splash_aligned_to_magpie_dark_and_light_neutral_ladder(self) -> None:
        # Must use exact Magpie neutral tokens matching web/style.css & tauri.conf.json
        for token in (
            'html[data-color-scheme="dark"]',
            'html[data-color-scheme="light"]',
            "--bg: #141418;",
            "--pane: #1C1D23;",
            "--card: #202228;",
            "--pill: #282B33;",
            "--bg: #ECEDF2;",
            "--pane: #F6F7FA;",
            "--card: #FFFFFF;",
            "--pill: #E8EAF0;",
            "html.is-transparent-overlay",
            "background: transparent !important;",
            "@media (prefers-reduced-motion: reduce)",
        ):
            self.assertIn(token, self.css, f"Missing Magpie splash token: {token}")

        # Must remove legacy deep-blue cold-start jump colors & heavy blur slop
        for banned in ("#0b1123", "#141c33", "#1e2d56", "#101830", "#090e1d", "#9b8cff", "horizon-glow", "orbit-blue"):
            self.assertNotIn(banned, self.css.lower(), f"Legacy splash slop token still present: {banned}")
            self.assertNotIn(banned, self.html.lower(), f"Legacy splash slop token still present in HTML: {banned}")

        self.assertIn("@media (prefers-color-scheme: light)", self.css)
        self.assertIn("<title>Avalon</title>", self.html)
        self.assertNotIn('data-color-scheme="dark"', self.html)
        self.assertIn("Avalon v3.5.4", self.html)

    def test_splash_strict_csp_and_node_syntax(self) -> None:
        # Strict CSP guardrails across desktop/dist
        self.assertNotIn("style=", self.html)
        self.assertNotIn(".style.", self.js)
        self.assertNotIn("innerHTML", self.js)
        self.assertNotIn("outerHTML", self.js)
        self.assertNotIn("insertAdjacentHTML", self.js)
        self.assertNotIn("eval(", self.js)
        # Splash must never falsely fire island_renderer_ready before dynamic-island.js renders
        self.assertNotIn("island_renderer_ready", self.js)
        # Splash syncs persisted color scheme & keeps hidden aux windows idle until summoned
        self.assertIn("avalon.color_scheme", self.js)
        self.assertIn("get_desktop_prefs", self.js)
        self.assertIn("set_color_scheme", self.js)
        self.assertIn("isAuxWindow", self.js)
        self.assertIn("window.__avalonSetWindowVisible", self.js)

        for filename in ("index.html", "splash.css", "splash.js"):
            self.assertTrue((DIST_DIR / filename).is_file(), f"Missing desktop/dist/{filename}")

        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run(
                [node_bin, "--check", str(DIST_DIR / "splash.js")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_v35_rc2_desktop_ux_security_and_adr05_guardrails(self) -> None:
        lib_rs = (TAURI_DIR / "src" / "lib.rs").read_text(encoding="utf-8")
        relay_rs = (TAURI_DIR / "src" / "relay.rs").read_text(encoding="utf-8")

        # 1. Lazy aux windows + visibility eval hooks + OS-level click-through cursor recovery watcher
        self.assertIn("fn notify_window_visibility(", lib_rs)
        self.assertIn("fn notify_window_visibility_by_label(", lib_rs)
        self.assertIn("window.__avalonSetWindowVisible && window.__avalonSetWindowVisible({flag});", lib_rs)
        self.assertGreaterEqual(lib_rs.count("notify_window_visibility("), 10)
        self.assertGreaterEqual(lib_rs.count("notify_window_visibility_by_label("), 5)
        self.assertIn("const ISLAND_CURSOR_POLL_MS: u64 = 50;", lib_rs)
        self.assertIn("struct IslandCursorWatcherGuard", lib_rs)
        self.assertIn("fn is_cursor_inside_island_hit_zone(", lib_rs)
        self.assertIn("fn ensure_island_cursor_watcher(", lib_rs)
        self.assertIn("window.cursor_position()", lib_rs)
        self.assertIn("ensure_island_cursor_watcher(app);", lib_rs)

        # 2. Unified tray left-click focusing main window (zero click/double-click flash) + grouped submenus
        self.assertNotIn("TrayIconEvent::DoubleClick", lib_rs)
        self.assertIn("SubmenuBuilder::new(app,", lib_rs)
        self.assertIn("claim_tray_click()", lib_rs)
        tray_ev_match = re.search(r"\.on_tray_icon_event\((.*?)\);\s*\n\s*if let Some\(icon\)", lib_rs, re.S)
        self.assertIsNotNone(tray_ev_match)
        self.assertIn("open_main_with_view(&app, port, None)", tray_ev_match.group(1))
        self.assertNotIn("toggle_quick_panel_internal", tray_ev_match.group(1))
        self.assertIn("for label in [MAIN_LABEL, ISLAND_LABEL]", lib_rs)

        # 3. Release build strictly blocks AVALON_DEV_REPO override & prioritizes resource_dir
        allow_fn = re.search(r"pub fn allow_dev_repo_fallback\(\) -> bool \{.*?\n\}\n", relay_rs, re.S)
        self.assertIsNotNone(allow_fn)
        self.assertIn("#[cfg(debug_assertions)]", allow_fn.group(0))
        self.assertIn("#[cfg(not(debug_assertions))]", allow_fn.group(0))
        self.assertNotIn("cfg!(debug_assertions)\n        || std::env::var(\"AVALON_DEV_REPO\")", relay_rs)

        # 4. Persisted color_scheme + unified window title "Avalon"
        self.assertIn("pub color_scheme: Option<String>,", relay_rs)
        self.assertIn("pub fn normalize_color_scheme(", relay_rs)
        self.assertIn('const APP_WINDOW_TITLE: &str = "Avalon";', lib_rs)
        self.assertIn("fn resolve_startup_color_scheme(", lib_rs)
        self.assertIn("fn apply_color_scheme_to_windows(", lib_rs)

        # 5. Exercise the published ADR and both NSIS hooks without the internal log.
        adr05_doc = TAURI_DIR / "ADR-05-NSIS-RELAY-GUARD.md"
        adr05_nsh = TAURI_DIR / "nsis" / "preserve-relay-hooks.nsh"
        self.assertTrue(adr05_doc.is_file())
        self.assertTrue(adr05_nsh.is_file())
        nsh_text = adr05_nsh.read_text(encoding="utf-8")
        self.assertIn("NSIS_HOOK_PREUNINSTALL", nsh_text)
        self.assertIn("NSIS_HOOK_POSTUNINSTALL", nsh_text)
        self.assertIn(r"$INSTDIR\.relay", nsh_text)
        self.assertIsNone(EMOJI_RE.search(nsh_text))
        adr_text = adr05_doc.read_text(encoding="utf-8")
        self.assertIn(r"%LOCALAPPDATA%\Avalon\.relay", adr_text)
        self.assertIn("nsis/preserve-relay-hooks.nsh", adr_text)
        for stage in ("PREUNINSTALL", "POSTUNINSTALL"):
            hook = re.search(rf"(?ms)^!macro NSIS_HOOK_{stage}\s+(.*?)^!macroend", nsh_text)
            self.assertIsNotNone(hook)
            body = hook.group(1)
            self.assertIn("IfSilent ", body)
            self.assertIn(r'IfFileExists "$INSTDIR\.relay\*.*"', body)
            self.assertNotRegex(body, r"(?im)^\s*(?:Delete|RMDir|Rename)\b")


if __name__ == "__main__":
    unittest.main()
