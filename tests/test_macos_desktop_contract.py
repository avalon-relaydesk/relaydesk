"""Contract and regression tests for the full native macOS Tauri v2 desktop shell:
- macOS overlay config (`tauri.macos.conf.json`) and Cargo `macos-private-api` feature
- `relay.rs` managed `.app` state-dir redirection (`~/Library/Application Support/Avalon/.relay`, 0o700),
  Python resolution priority, Homebrew/user PATH injection, Unix process-group cleanup, and `launchd`
- `lib.rs` native macOS menu bar (`Avalon`/`编辑`/`窗口` + PredefinedMenuItem Edit shortcuts),
  `RunEvent::Reopen` main-window restoration, Spaces overlay pinning, CoreGraphics drag button query,
  and monochrome template menu bar tray icon
- `gen_icons.py` Big Sur safe-margin `icon.icns` (`ic10` + Retina chunks) and 44x44 `tray-template.png`
- `stage_macos_python.sh` strict LF endings, pinned SHA-256 digests, pruning, and import smoke check
- Offline splash macOS recovery guidance, `AbortSignal.timeout` fallback, and Gatekeeper README docs
"""
from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import unittest

from tests.test_v35_desktop_wave_a import _check_balanced_delimiters

REPO_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_DIR = REPO_ROOT / "desktop"
TAURI_DIR = DESKTOP_DIR / "src-tauri"
DIST_DIR = DESKTOP_DIR / "dist"
SCRIPTS_DIR = DESKTOP_DIR / "scripts"
EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")


class MacosDesktopConfigAndRustContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base_conf = json.loads((TAURI_DIR / "tauri.conf.json").read_text(encoding="utf-8"))
        self.macos_conf = json.loads((TAURI_DIR / "tauri.macos.conf.json").read_text(encoding="utf-8"))
        self.cargo_toml = (TAURI_DIR / "Cargo.toml").read_text(encoding="utf-8")
        self.relay_rs = (TAURI_DIR / "src" / "relay.rs").read_text(encoding="utf-8")
        self.lib_rs = (TAURI_DIR / "src" / "lib.rs").read_text(encoding="utf-8")

    def test_macos_overlay_config_and_cargo_private_api_feature(self) -> None:
        # Base tauri.conf.json keeps bundled-python out of Linux/dev builds while declaring macOSPrivateApi
        self.assertNotIn("bundled-python/", self.base_conf["bundle"]["resources"])
        self.assertIs(self.base_conf["app"]["macOSPrivateApi"], True)

        # macOS overlay config contract
        self.assertIs(self.macos_conf["app"]["macOSPrivateApi"], True)
        self.assertEqual(self.macos_conf["bundle"]["targets"], ["app", "dmg"])
        self.assertEqual(self.macos_conf["bundle"]["resources"]["bundled-python/"], "python/")
        self.assertEqual(
            self.macos_conf["bundle"]["resources"]["icons/tray-template.png"],
            "icons/tray-template.png",
        )
        mac_cfg = self.macos_conf["bundle"]["macOS"]
        self.assertEqual(mac_cfg["minimumSystemVersion"], "12.0")
        self.assertIsNone(mac_cfg["signingIdentity"])
        self.assertEqual(mac_cfg["dmg"]["windowSize"], {"width": 660, "height": 400})

        # Cargo.toml enables macos-private-api in top-level [dependencies] so tauri-build::manifest::check finds it
        self.assertIn(
            'tauri = { version = "2", features = ["tray-icon", "image-png", "macos-private-api"] }',
            self.cargo_toml,
        )
        self.assertNotIn('[target.\'cfg(target_os = "macos")\'.dependencies]', self.cargo_toml)

    def test_relay_rs_macos_state_dir_python_priority_path_pgid_and_launchd(self) -> None:
        # Managed .app bundle state redirection to $HOME/Library/Application Support/Avalon/.relay (0o700)
        for token in (
            "pub fn is_macos_app_translocation_dir(",
            "pub fn is_managed_macos_bundle_dir(",
            ".app/contents/resources",
            "/applications/",
            "/apptranslocation/",
            "PYTHONDONTWRITEBYTECODE",
            "if is_macos_app_translocation_dir(&repo) {",
            '.join("Library")',
            '.join("Application Support")',
            '.join("Avalon")',
            '.join(".relay")',
            "Permissions::from_mode(0o700)",
            'parent.join("Resources")',
        ):
            self.assertIn(token, self.relay_rs, f"Missing macOS state/bundle token in relay.rs: {token}")

        # Python candidate priority order on macOS
        py_fn = re.search(r"fn macos_python_candidates\(.*?\n\}\n", self.relay_rs, re.S)
        self.assertIsNotNone(py_fn)
        py_body = py_fn.group(0)
        ordered_tokens = (
            'repo.join("python").join("bin").join("python3")',
            '.join("Application Support")',
            'repo.join(".venv").join("bin").join("python3")',
            '"/opt/homebrew/bin/python3"',
            '"/usr/local/bin/python3"',
            '"/Library/Frameworks/Python.framework/Versions/Current/bin/python3"',
        )
        prev_idx = -1
        for tok in ordered_tokens:
            idx = py_body.find(tok)
            self.assertGreater(idx, prev_idx, f"macOS Python candidate out of order: {tok}")
            prev_idx = idx

        # PATH injection, Unix process_group(0), negative -pgid kill, launchd autostart + kickstart
        for token in (
            "pub fn build_macos_augmented_path(",
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "/.local/bin",
            "/.cargo/bin",
            "cmd.process_group(0);",
            "let pgid_neg = -pid;",
            "const SIGTERM: i32 = 15;",
            "const SIGKILL: i32 = 9;",
            "pub fn ensure_macos_autostart_with_resource(",
            "AVALON_DISABLE_MACOS_AUTOSTART",
            '"install-macos"',
            "/bin/launchctl",
            '"kickstart"',
            "org.avalon.relaydesk",
            "pub fn ensure_windows_autostart_with_resource(",
            "fn macos_bundle_state_dir_python_priority_path_and_resources_root()",
        ):
            self.assertIn(token, self.relay_rs, f"Missing macOS runtime token in relay.rs: {token}")

    def test_lib_rs_macos_menu_reopen_spaces_drag_and_template_tray(self) -> None:
        for token in (
            "fn build_macos_app_menu(",
            "app.set_menu(app_menu)?;",
            'SubmenuBuilder::new(app, "Avalon")',
            'SubmenuBuilder::new(app, "编辑")',
            'SubmenuBuilder::new(app, "窗口")',
            "PredefinedMenuItem::about(",
            "PredefinedMenuItem::hide(",
            "PredefinedMenuItem::hide_others(",
            "PredefinedMenuItem::show_all(",
            "PredefinedMenuItem::undo(",
            "PredefinedMenuItem::redo(",
            "PredefinedMenuItem::cut(",
            "PredefinedMenuItem::copy(",
            "PredefinedMenuItem::paste(",
            "PredefinedMenuItem::select_all(",
            "PredefinedMenuItem::minimize(",
            "PredefinedMenuItem::close_window(",
            '.accelerator("Cmd+Q")',
            '"app_quit" => {',
            "fn handle_app_menu_event(",
            "tauri::RunEvent::Reopen { .. } => {",
            "!win.is_visible().unwrap_or(false)",
            "win.is_minimized().unwrap_or(false)",
            "win.set_visible_on_all_workspaces(true)",
            '#[link(name = "CoreGraphics", kind = "framework")]',
            "fn CGEventSourceButtonState(state_id: i32, button: u32) -> bool;",
            'let top_offset = if cfg!(target_os = "macos") { 10.0 } else { 44.0 };',
            '.show_menu_on_left_click(cfg!(target_os = "macos"))',
            'if cfg!(not(target_os = "macos"))',
            "fn load_macos_tray_template_icon(",
            "tray-template.png",
            ".icon_as_template(true)",
            "ensure_macos_autostart_with_resource(port, resource_dir.as_deref())",
            "ensure_windows_autostart_with_resource(port, resource_dir.as_deref())",
        ):
            self.assertIn(token, self.lib_rs, f"Missing macOS native UX token in lib.rs: {token}")

        # Reopen handler must NOT blindly skip reopen when has_visible_windows is true (overlays may be visible)
        reopen_match = re.search(r"tauri::RunEvent::Reopen\s*\{.*?\}\s*=>\s*\{(.*?)\n\s*_ =>", self.lib_rs, re.S)
        self.assertIsNotNone(reopen_match)
        self.assertNotIn("has_visible_windows", reopen_match.group(1))
        self.assertIn("open_main_with_view(&handle, port, None)", reopen_match.group(1))

        # Minimize event covers Focused(_) with hidden-window safety guard
        self.assertIn("WindowEvent::Resized(_) | WindowEvent::Focused(_)", self.lib_rs)
        self.assertIn("!matches!(event, WindowEvent::Focused(false))", self.lib_rs)

    def test_rust_delimiters_emoji_and_unix_import_guardrails(self) -> None:
        for name, src in (("relay.rs", self.relay_rs), ("lib.rs", self.lib_rs)):
            self.assertEqual(_check_balanced_delimiters(src), (0, 0, 0), f"Lexical imbalance in {name}")
            self.assertEqual(src.count("{"), src.count("}"), f"Raw brace imbalance in {name}")
            self.assertEqual(src.count("("), src.count(")"), f"Raw paren imbalance in {name}")
            self.assertEqual(src.count("["), src.count("]"), f"Raw bracket imbalance in {name}")
            self.assertIsNone(EMOJI_RE.search(src), f"Emoji found in {name}")
            for line_no, line in enumerate(src.splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("use std::os::unix") or stripped.startswith("use std::os::windows"):
                    self.assertNotEqual(line, stripped, f"Top-level OS import at {name}:{line_no}")


class MacosIconsStagingAndDocsContractTests(unittest.TestCase):
    def test_gen_icons_produces_big_sur_ic10_retina_icns_and_monochrome_tray_template(self) -> None:
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow (PIL) not installed in current Python environment")
        from desktop.scripts import gen_icons

        with tempfile.TemporaryDirectory(prefix="avalon-macos-icons-") as tmp:
            out_dir = Path(tmp) / "icons"
            outputs = gen_icons.generate_icons(out_dir)
            names = {p.name for p in outputs}
            self.assertTrue(
                {
                    "32x32.png",
                    "128x128.png",
                    "128x128@2x.png",
                    "icon.png",
                    "tray-template.png",
                    "icon.ico",
                    "icon.icns",
                }.issubset(names)
            )

            # Parse ICNS container and verify ic10 (1024px), Retina chunks, and ~10% safe margin
            icns_raw = (out_dir / "icon.icns").read_bytes()
            self.assertEqual(icns_raw[:4], b"icns")
            total_len = struct.unpack(">I", icns_raw[4:8])[0]
            self.assertEqual(total_len, len(icns_raw))
            chunks: dict[bytes, tuple[int, int]] = {}
            pos = 8
            while pos < len(icns_raw):
                tag = icns_raw[pos : pos + 4]
                chunk_len = struct.unpack(">I", icns_raw[pos + 4 : pos + 8])[0]
                payload = icns_raw[pos + 8 : pos + chunk_len]
                self.assertEqual(payload[:8], b"\x89PNG\r\n\x1a\n", f"Chunk {tag!r} is not PNG")
                with Image.open(BytesIO(payload)) as img:
                    chunks[tag] = img.size
                    if tag == b"ic10":
                        self.assertEqual(img.size, (1024, 1024))
                        # Big Sur ~10% transparent safe margin (~100px each side)
                        self.assertEqual(img.getpixel((0, 0))[3], 0)
                        self.assertEqual(img.getpixel((50, 50))[3], 0)
                        self.assertEqual(img.getpixel((974, 974))[3], 0)
                        # Artwork center is fully opaque
                        self.assertEqual(img.getpixel((512, 512))[3], 255)
                pos += chunk_len

            expected_chunks = {
                b"icp4": (16, 16),
                b"ic11": (32, 32),
                b"icp5": (32, 32),
                b"ic12": (64, 64),
                b"icp6": (64, 64),
                b"ic07": (128, 128),
                b"ic13": (256, 256),
                b"ic08": (256, 256),
                b"ic14": (512, 512),
                b"ic09": (512, 512),
                b"ic10": (1024, 1024),
            }
            for tag, dims in expected_chunks.items():
                self.assertEqual(chunks.get(tag), dims, f"Missing or wrong size ICNS chunk {tag!r}")

            # Verify 44x44 monochrome pure-black transparent tray-template.png
            with Image.open(out_dir / "tray-template.png") as tmpl:
                self.assertEqual(tmpl.size, (44, 44))
                self.assertEqual(tmpl.mode, "RGBA")
                self.assertEqual(tmpl.getpixel((0, 0))[3], 0)
                self.assertEqual(tmpl.getpixel((43, 43))[3], 0)
                rgba_bytes = tmpl.tobytes()
                nonzero_count = 0
                for idx in range(0, len(rgba_bytes), 4):
                    r, g, b, a = rgba_bytes[idx : idx + 4]
                    if a > 0:
                        nonzero_count += 1
                        self.assertEqual((r, g, b), (0, 0, 0), "Template icon must use pure-black RGB")
                coverage = nonzero_count / (44 * 44)
                self.assertGreater(coverage, 0.08)
                self.assertLess(coverage, 0.75)

    def test_stage_macos_python_script_lf_pinned_sha256_and_syntax(self) -> None:
        script_path = SCRIPTS_DIR / "stage_macos_python.sh"
        self.assertTrue(script_path.is_file())
        raw = script_path.read_bytes()
        self.assertNotIn(b"\r", raw, "stage_macos_python.sh must use strict LF line endings")
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("#!/usr/bin/env bash\n"))
        for token in (
            "set -euo pipefail",
            "--arch",
            "aarch64-apple-darwin",
            "x86_64-apple-darwin",
            "astral-sh/python-build-standalone",
            "install_only_stripped.tar.gz",
            "shasum -a 256",
            "file -bL",
            "--only-binary=:all:",
            "requirements-binding.txt",
            "websockets==15.0.1",
            "__pycache__",
            "/test",
            'find "${OUT_DIR}" -type l ! -exec test -e {} \\; -delete',
            "import sys, cryptography, nacl, websockets",
            "bundled-python",
        ):
            self.assertIn(token, text, f"Missing token in stage_macos_python.sh: {token}")

        # Verify Intel macOS cryptography <49 PEP 508 constraint in requirements-binding.txt
        req_text = (REPO_ROOT / "requirements-binding.txt").read_text(encoding="utf-8")
        self.assertIn('cryptography>=41; sys_platform != "darwin" or platform_machine != "x86_64"', req_text)
        self.assertIn('cryptography>=41,<49; sys_platform == "darwin" and platform_machine == "x86_64"', req_text)
        self.assertIn("PyNaCl>=1.5", req_text)

        # Verify run_icons.mjs prefers AVALON_PYTHON and repo .venv before system python
        run_icons = (SCRIPTS_DIR / "run_icons.mjs").read_text(encoding="utf-8")
        self.assertIn("process.env.AVALON_PYTHON", run_icons)
        self.assertIn("'.venv', 'bin', 'python3'", run_icons)
        self.assertIn("'.venv', 'Scripts', 'python.exe'", run_icons)
        node_bin = shutil.which("node")
        if node_bin:
            proc_mjs = subprocess.run(
                [node_bin, "--check", str(SCRIPTS_DIR / "run_icons.mjs")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_mjs.returncode, 0, proc_mjs.stdout + proc_mjs.stderr)

        # Verify two distinct 64-hex SHA-256 constants are pinned
        sha_matches = re.findall(r'SHA256_(?:AARCH64|X86_64)="([0-9a-f]{64})"', text)
        self.assertEqual(len(sha_matches), 2)
        self.assertEqual(len(set(sha_matches)), 2)

        bash_bin = shutil.which("bash")
        if not bash_bin:
            git_bash = Path("C:/Program Files/Git/bin/bash.exe")
            if git_bash.is_file():
                bash_bin = str(git_bash)
        if bash_bin:
            proc = subprocess.run(
                [bash_bin, "-n", str(script_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_splash_offline_macos_guidance_abort_fallback_and_readme(self) -> None:
        html = (DIST_DIR / "index.html").read_text(encoding="utf-8")
        js = (DIST_DIR / "splash.js").read_text(encoding="utf-8")
        readme = (DESKTOP_DIR / "README.md").read_text(encoding="utf-8")

        self.assertIn("launchctl kickstart", html)
        self.assertIn("org.avalon.relaydesk", html)
        self.assertIn("python3 -m desk.server", html)
        self.assertNotIn("style=", html)

        self.assertIn("function fetchWithTimeout(", js)
        self.assertIn("typeof AbortSignal.timeout === 'function'", js)
        self.assertIn("new AbortController()", js)
        self.assertIn("launchctl kickstart", js)
        self.assertIn("python3 -m desk.server", js)
        self.assertNotIn("innerHTML", js)
        self.assertNotIn(".style.", js)

        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run(
                [node_bin, "--check", str(DIST_DIR / "splash.js")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        for token in (
            "tauri.macos.conf.json",
            "stage_macos_python.sh",
            "aarch64-apple-darwin",
            "x86_64-apple-darwin",
            "Keep Gatekeeper enabled",
            "notarize the app",
            "~/Library/Application Support/Avalon/.relay",
            "tray-template.png",
            "AVALON_DISABLE_MACOS_AUTOSTART",
        ):
            self.assertIn(token, readme, f"Missing macOS documentation token in desktop/README.md: {token}")
        self.assertNotIn("xattr -cr /Applications/", readme)


if __name__ == "__main__":
    unittest.main()
