"""Verification suite for Avalon v3.3 Pillar 2 & Pillar 4:
- Draggable edge-dock Dynamic Island snap math, multi-monitor workarea clamping,
  atomic layout persistence (0o600), and non-composited side-dock width >= 48
- GTK3 + Tauri v2 native bridge parity, popup/tray dock menus, Windows WebView2 sizing
- Windows Tauri bundled Python CI overlay, relay.rs resources state-dir guard,
  privacy hygiene (`备注-` gate), and 9-site v3.3.0 version alignment
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest

from desk import windows_avalon_bundle
from desktop import avalon_native
from probes import publication_check

REPO_ROOT = Path(__file__).resolve().parents[1]
EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")


class IslandEdgeDockTests(unittest.TestCase):
    def test_compute_island_snap_top_left_right_and_exact_96px_threshold(self):
        workarea = (0, 0, 1920, 1080)
        # Centered pill inside 520x420 stage: hx=110, hw=300 -> pill center offset = 260
        hit = (110, 4, 300, 52)

        # Exact left boundary: cx = -164 + 260 = 96 -> snaps to left
        snap_left_edge = avalon_native.compute_island_snap(-164, 300, hit, workarea, 520, 420)
        self.assertEqual(snap_left_edge["dock"], "left")
        self.assertEqual(snap_left_edge["x"], 0)
        self.assertGreaterEqual(snap_left_edge["y"], 0)
        self.assertLessEqual(snap_left_edge["y"], 1080 - 420)

        # 1px inside threshold: cx = -163 + 260 = 97 -> snaps to top
        snap_just_inside_left = avalon_native.compute_island_snap(-163, 300, hit, workarea, 520, 420)
        self.assertEqual(snap_just_inside_left["dock"], "top")
        self.assertEqual(snap_just_inside_left["x"], (1920 - 520) // 2)
        self.assertEqual(snap_just_inside_left["y"], 6)

        # Exact right boundary: cx = 1564 + 260 = 1824 == 1920 - 96 -> snaps to right
        snap_right_edge = avalon_native.compute_island_snap(1564, 420, hit, workarea, 520, 420)
        self.assertEqual(snap_right_edge["dock"], "right")
        self.assertEqual(snap_right_edge["x"], 1920 - 520)

        # 1px inside right threshold: cx = 1563 + 260 = 1823 < 1824 -> snaps to top
        snap_just_inside_right = avalon_native.compute_island_snap(1563, 420, hit, workarea, 520, 420)
        self.assertEqual(snap_just_inside_right["dock"], "top")
        self.assertEqual(snap_just_inside_right["x"], (1920 - 520) // 2)
        self.assertEqual(snap_just_inside_right["y"], 6)

    def test_compute_island_snap_multi_monitor_offset_and_vertical_clamping(self):
        # Secondary monitor to the right with top bar of 40px
        right_mon = SimpleNamespace(x=1920, y=40, width=2560, height=1400)
        hit = (6, 136, 44, 148)  # Left-dock vertical capsule (center offset x=28, y=210)

        # Dragged above workarea top near left edge -> clamped strictly to y=40 (y_ratio=0.0)
        snap_top_clamp = avalon_native.compute_island_snap(1930, -250, hit, right_mon, 520, 420)
        self.assertEqual(snap_top_clamp["dock"], "left")
        self.assertEqual(snap_top_clamp["x"], 1920)
        self.assertEqual(snap_top_clamp["y"], 40)
        self.assertEqual(snap_top_clamp["y_ratio"], 0.0)

        # Dragged far below workarea bottom near right edge -> clamped to 40 + 1400 - 420 = 1020
        snap_bot_clamp = avalon_native.compute_island_snap(4400, 2200, hit, right_mon, 520, 420)
        self.assertEqual(snap_bot_clamp["dock"], "right")
        self.assertEqual(snap_bot_clamp["x"], 1920 + 2560 - 520)
        self.assertEqual(snap_bot_clamp["y"], 40 + 1400 - 420)
        self.assertEqual(snap_bot_clamp["y_ratio"], 1.0)

        # Negative X monitor (left of primary)
        left_mon = (-1920, 0, 1920, 1040)
        snap_neg_left = avalon_native.compute_island_snap(-1900, 300, hit, left_mon, 520, 420)
        self.assertEqual(snap_neg_left["dock"], "left")
        self.assertEqual(snap_neg_left["x"], -1920)
        self.assertTrue(0 <= snap_neg_left["y"] <= 1040 - 420)

        snap_neg_top = avalon_native.compute_island_snap(-1100, 120, hit, left_mon, 520, 420)
        self.assertEqual(snap_neg_top["dock"], "top")
        self.assertEqual(snap_neg_top["x"], -1920 + (1920 - 520) // 2)
        self.assertEqual(snap_neg_top["y"], 6)

    def test_island_layout_persistence_fallback_and_0600_perms(self):
        with tempfile.TemporaryDirectory(prefix="v33-layout-") as tmp:
            layout_path = Path(tmp) / "avalon" / "island-layout.json"

            # Missing file -> safe default
            self.assertEqual(
                avalon_native.load_island_layout(layout_path),
                {"dock": "top", "y_ratio": 0.5},
            )

            # Atomic save + round-trip
            saved = avalon_native.save_island_layout(layout_path, {"dock": "LEFT", "y_ratio": 0.375})
            self.assertEqual(saved, {"dock": "left", "y_ratio": 0.375})
            self.assertTrue(layout_path.is_file())
            if os.name == "posix":
                self.assertEqual(layout_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                avalon_native.load_island_layout(layout_path),
                {"dock": "left", "y_ratio": 0.375},
            )

            # Corrupt JSON -> safe default
            layout_path.write_text("{corrupt json", encoding="utf-8")
            self.assertEqual(
                avalon_native.load_island_layout(layout_path),
                {"dock": "top", "y_ratio": 0.5},
            )

            # Invalid dock / non-finite / out-of-range y_ratio sanitized cleanly
            layout_path.write_text(json.dumps({"dock": "bottom", "y_ratio": 9.5}), encoding="utf-8")
            self.assertEqual(
                avalon_native.load_island_layout(layout_path),
                {"dock": "top", "y_ratio": 1.0},
            )

            # Symlink rejected on load
            if os.name == "posix":
                real_target = Path(tmp) / "real.json"
                real_target.write_text(json.dumps({"dock": "right", "y_ratio": 0.2}), encoding="utf-8")
                sym_path = Path(tmp) / "sym-layout.json"
                sym_path.symlink_to(real_target)
                self.assertEqual(
                    avalon_native.load_island_layout(sym_path),
                    {"dock": "top", "y_ratio": 0.5},
                )

    def test_island_url_dock_param_and_non_composited_side_dock_width(self):
        self.assertEqual(
            avalon_native.relay_view_url(8765, island=True, dock="left"),
            "http://127.0.0.1:8765/?island=1&dock=left",
        )
        self.assertEqual(
            avalon_native.relay_view_url(8765, island=True, dock="right"),
            "http://127.0.0.1:8765/?island=1&dock=right",
        )
        self.assertEqual(
            avalon_native.relay_view_url(8765, island=True, dock="invalid"),
            "http://127.0.0.1:8765/?island=1&dock=top",
        )

        # clamp_hit_rect keeps min width 48
        self.assertEqual(avalon_native.clamp_hit_rect(6, 130, 44, 148), (6, 130, 48, 148))

        # Non-composited fallback lowers min width from 210 to 48 for left/right side-dock
        self.assertEqual(avalon_native.compute_non_composited_island_size(44, 150, dock="left"), (48, 150))
        self.assertEqual(avalon_native.compute_non_composited_island_size(56, 160, dock="right"), (56, 160))
        self.assertEqual(avalon_native.compute_non_composited_island_size(60, 52, dock="top"), (210, 52))

    def test_gtk3_native_contracts_and_clipboard_security(self):
        src = (REPO_ROOT / "desktop" / "avalon_native.py").read_text(encoding="utf-8")
        # Clipboard JS read/write remains disabled in WebKit settings!
        self.assertIn("settings.set_javascript_can_access_clipboard(False)", src)
        # Required bridge methods & actions
        for token in (
            "islandStartDrag:",
            "setIslandDock:",
            "resetIslandPosition:",
            "showIslandMenu:",
            "quitApp:",
            "copyText:",
            "island_start_drag",
            "island_set_dock",
            "island_reset_position",
            "show_island_menu",
            "copy_text",
            "window.__avalonSetIslandDock",
            "configure-event",
            "SELECTION_CLIPBOARD",
        ):
            self.assertIn(token, src)
        # Dock menu labels present in BOTH _popup_island_menu and _build_tray
        for label in ("顶部停靠", "左侧停靠", "右侧停靠", "重置回顶部居中"):
            self.assertGreaterEqual(src.count(label), 2, f"Expected {label!r} in both popup and tray menus")
        # Zero emojis in GTK3 native shell
        self.assertIsNone(EMOJI_RE.search(src))


class WindowsTauriBundleAndHygieneTests(unittest.TestCase):
    def test_tauri_configs_rust_dock_and_resources_state_guard(self):
        tauri_dir = REPO_ROOT / "desktop" / "src-tauri"
        base_conf = json.loads((tauri_dir / "tauri.conf.json").read_text(encoding="utf-8"))
        win_conf = json.loads((tauri_dir / "tauri.windows.conf.json").read_text(encoding="utf-8"))

        # Base tauri.conf.json keeps all 4 windows and does not require bundled-python on Linux/dev
        self.assertEqual(len(base_conf["app"]["windows"]), 4)
        self.assertNotIn("bundled-python/", base_conf["bundle"]["resources"])
        self.assertEqual(win_conf["bundle"]["resources"]["bundled-python/"], "python/")

        win_map = {w["label"]: w for w in base_conf["app"]["windows"]}
        self.assertTrue(win_map["main"]["decorations"])
        self.assertEqual(win_map["main"]["title"], "Avalon")
        self.assertFalse(win_map["main"]["visible"])
        self.assertNotIn("theme", win_map["main"])
        self.assertFalse(win_map["dynamic-island"]["shadow"])
        self.assertFalse(win_map["saber-pet"]["shadow"])

        build_rs = (tauri_dir / "build.rs").read_text(encoding="utf-8")
        self.assertIn("AppManifest::new().commands", build_rs)
        self.assertIsNone(EMOJI_RE.search(build_rs))

        default_cap = json.loads((tauri_dir / "capabilities" / "default.json").read_text(encoding="utf-8"))
        self.assertIn("core:window:allow-start-dragging", default_cap["permissions"])
        self.assertIn("allow-toggle-dynamic-island", default_cap["permissions"])
        self.assertIn("allow-set-island-hit-rect", default_cap["permissions"])
        self.assertIn("allow-show-island-menu", default_cap["permissions"])
        self.assertIn("allow-window-close", default_cap["permissions"])
        self.assertIn("allow-quit-app", default_cap["permissions"])

        lib_rs = (tauri_dir / "src" / "lib.rs").read_text(encoding="utf-8")
        for token in (
            "fn island_start_drag",
            "fn island_set_dock",
            "fn island_get_dock",
            "fn island_reset_position",
            "fn set_island_hit_rect",
            "expanded: Option<bool>",
            "fn show_island_menu",
            "let _ = (x, y);",
            "fn quit_app",
            "work_area()",
            "app_config_dir()",
            "island-layout.json",
            "WindowEvent::Moved",
            "window.__avalonSetIslandDock",
            "LogicalSize::new",
            "popup_menu",
            "顶部停靠",
            "左侧停靠",
            "右侧停靠",
            "重置回顶部居中",
        ):
            self.assertIn(token, lib_rs)
        self.assertIsNone(EMOJI_RE.search(lib_rs))

        relay_rs = (tauri_dir / "src" / "relay.rs").read_text(encoding="utf-8")
        self.assertIn('OsStr::new("resources")', relay_rs)
        self.assertIn("LOCALAPPDATA", relay_rs)
        self.assertIn("relay_island_url_with_dock", relay_rs)
        self.assertIn('assert_eq!(info.version, "3.5.5");', relay_rs)
        self.assertIsNone(EMOJI_RE.search(relay_rs))

    def test_ci_workflows_and_run_icons_windows_fixes(self):
        run_icons = (REPO_ROOT / "desktop" / "scripts" / "run_icons.mjs").read_text(encoding="utf-8")
        py_pos = run_icons.find("['python', [scriptPath]]")
        py_launcher_pos = run_icons.find("['py', ['-3', scriptPath]]")
        self.assertGreater(py_pos, 0)
        self.assertGreater(py_launcher_pos, py_pos, "run_icons.mjs must prefer python before py -3 on Windows")

        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("-r requirements-binding.txt", ci_yml)
        self.assertIn("mcp==2.3.0", ci_yml)

        win_yml = (REPO_ROOT / ".github" / "workflows" / "windows-release.yml").read_text(encoding="utf-8")
        for required in (
            "Pillow",
            "-r requirements-binding.txt",
            "python-3.13.17-embed-amd64.zip",
            "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38",
            "desktop/src-tauri/bundled-python",
            "python313._pth",
            "Lib/site-packages",
            "import site",
            "win_amd64",
            "websockets==15.0.1",
            "--config src-tauri/tauri.windows.conf.json",
            "RelayDesk-Windows-Portable-",
            "relaydesk-windows-",
            "startsWith(github.ref, 'refs/tags/v')",
            "softprops/action-gh-release@",
        ):
            self.assertIn(required, win_yml)
        self.assertRegex(win_yml, r"softprops/action-gh-release@[0-9a-f]{40}")

    def test_privacy_hygiene_gitignore_and_publication_check_blocks_private_notes(self):
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/docs/备注-*.md", gitignore)
        self.assertIn("desktop/src-tauri/bundled-python/", gitignore)

        self.assertIsNotNone(publication_check.path_issue(Path("docs/备注-test.md")))
        self.assertIsNotNone(publication_check.path_issue(Path("notes/sub/备注-private.md")))
        self.assertIsNone(publication_check.path_issue(Path("docs/protocol.md")))

    def test_nine_site_v330_version_alignment(self):
        tauri_dir = REPO_ROOT / "desktop" / "src-tauri"
        tauri_conf = json.loads((tauri_dir / "tauri.conf.json").read_text(encoding="utf-8"))
        desktop_pkg = json.loads((REPO_ROOT / "desktop" / "package.json").read_text(encoding="utf-8"))
        cargo_toml = (tauri_dir / "Cargo.toml").read_text(encoding="utf-8")
        relay_rs = (tauri_dir / "src" / "relay.rs").read_text(encoding="utf-8")
        splash_html = (REPO_ROOT / "desktop" / "dist" / "index.html").read_text(encoding="utf-8")
        saber_agent_py = (REPO_ROOT / "saber_agent" / "agent.py").read_text(encoding="utf-8")
        desktop_readme = (REPO_ROOT / "desktop" / "README.md").read_text(encoding="utf-8")
        docker_compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        win_yml = (REPO_ROOT / ".github" / "workflows" / "windows-release.yml").read_text(encoding="utf-8")

        from saber_agent import runtime_protocol as saber_runtime_protocol

        expected = saber_runtime_protocol.SABER_VERSION
        self.assertEqual(expected, "3.5.5")
        major_minor = ".".join(expected.split(".")[:2])
        self.assertEqual(avalon_native.APP_VERSION, expected)
        self.assertEqual(tauri_conf["version"], expected)
        self.assertEqual(desktop_pkg["version"], expected)
        self.assertIn(f'version = "{expected}"', cargo_toml)
        self.assertIn(f'APP_VERSION: &str = "{expected}"', relay_rs)
        self.assertIn(f"Avalon v{expected}", splash_html)
        self.assertEqual(windows_avalon_bundle.BUNDLE_VERSION, expected)
        self.assertIn("SABER_VERSION", saber_agent_py)
        self.assertIn(expected, desktop_readme)
        self.assertIn(f"avalon-rendezvous-relay:{major_minor}", docker_compose)
        self.assertTrue("steps.meta.outputs.release_version" in win_yml or "steps.ver.outputs.tag" in win_yml)


if __name__ == "__main__":
    unittest.main()
