"""Tests for Avalon native desktop shell helpers and loopback session bootstrap."""
from contextlib import ExitStack
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from desk.admin import init
from desk.server import Relay
from desktop import avalon_native


class DesktopNativeTests(unittest.TestCase):
    def test_extensions_and_data_views_share_desktop_entry_points(self):
        root = Path(__file__).resolve().parents[1]
        splash = (root / "desktop/dist/splash.js").read_text(encoding="utf-8")
        relay = (root / "desktop/src-tauri/src/relay.rs").read_text(encoding="utf-8")
        tray = (root / "desktop/src-tauri/src/lib.rs").read_text(encoding="utf-8")
        sidebar = (root / "web/index.html").read_text(encoding="utf-8")
        for view in ("extensions", "library", "artifacts", "grants", "connections"):
            self.assertEqual(avalon_native.sanitize_view(view.upper()), view)
            self.assertEqual(avalon_native.relay_view_url(19435, view), f"http://127.0.0.1:19435/?view={view}")
            self.assertIn(f"'{view}',", splash.split("const params", 1)[0])
            self.assertIn(f'"{view}",', relay.split("ALLOWED_VIEWS", 1)[1].split("];", 1)[0])
            self.assertIn(f'with_id("view_{view}"', tray)
            self.assertIn(f'.item(&view_{view})', tray)
            self.assertIn(f'id="{view}-nav"', sidebar)
            self.assertIn(f'id="{view}-view"', sidebar)
        self.assertIsNone(avalon_native.sanitize_view("extensions&view=gateway"))
        self.assertIsNone(avalon_native.sanitize_view("https://example.invalid"))
        self.assertIn('with_id("island_view_grants", "成员授权")', tray)
        self.assertNotIn('Some("team")', tray)
        self.assertIn("std::env::args_os()", tray)
        self.assertEqual(tray.count("relay::parse_single_instance_view(&argv)"), 2)
        self.assertIn("info.target_view =", tray)
        self.assertNotIn("desk.server --host", splash)

    def test_native_launch_targets_are_canonical_online_and_offline(self):
        app = avalon_native.AvalonNativeApp.__new__(avalon_native.AvalonNativeApp)
        app.port = 19435
        app.auto_login = False
        with patch.object(avalon_native, "probe_relay") as probe, patch.object(avalon_native.threading, "Thread"):
            for requested, expected in (("TEAM", "grants"), ("grants", "grants"), ("Library", "library"),
                                         ("artifacts", "artifacts"), ("extensions", "extensions"),
                                         ("connections", "connections"), ("team&x=y", "")):
                with self.subTest(requested=requested):
                    for online in (False, True):
                        probe.return_value = {"ok": online}
                        target = Mock()
                        app._load_target(target, requested, compact=False)
                        base = "http://127.0.0.1:19435/" if online else avalon_native.SPLASH_INDEX.as_uri()
                        field = "view" if online else "target_view"
                        target.load_uri.assert_called_once_with(base + (f"?{field}={expected}" if expected else ""))

    @unittest.skipUnless(shutil.which("node"), "Node is needed for the isolated splash script")
    def test_splash_receives_cold_launch_and_later_activation_without_network(self):
        script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const source = require('node:fs').readFileSync(process.argv[1], 'utf8');
async function redirect(search, initial, later) {
  const mock = {classList: {add() {}}, dataset: {}, addEventListener() {}};
  const document = {documentElement: mock, body: mock, getElementById: () => mock};
  let destination;
  const window = {location: {search, replace(url) { destination = url; }},
    __TAURI__: {core: {invoke: async (op, args) => {
      if (op === 'get_desktop_info') return {target_view: initial, relay_port: 19435};
      if (op === 'check_relay_health') return {ok: true, port: args.port};
      return {};
    }}}};
  vm.runInNewContext(source, {window, document, navigator: {}, URLSearchParams, clearTimeout});
  if (later) window.__avalonSetTargetView(later);
  window.__avalonSetWindowVisible(true);
  await new Promise(resolve => setImmediate(resolve));
  return destination;
}
(async () => {
  const base = 'http://127.0.0.1:19435/';
  for (const name of ['extensions', 'library', 'artifacts', 'grants', 'connections']) {
    assert.equal(await redirect('', name), base + '?view=' + name);
  }
  assert.equal(await redirect('?target_view=TEAM', 'library'), base + '?view=grants');
  assert.equal(await redirect('', 'library', 'extensions'), base + '?view=extensions');
  assert.equal(await redirect('', 'extensions', 'team'), base + '?view=grants');
  assert.equal(await redirect('', 'library', 'bad&view=desk'), base + '?view=library');
  assert.equal(await redirect('', 'bad&view=desk'), base);
  assert.equal(await redirect('?panel=quick', 'library', 'team'), base + '?view=allowances&compact=1');
  assert.equal(await redirect('?pet=1', 'extensions'), base + '?pet=1');
  assert.equal(await redirect('?island=1', 'artifacts'), base + '?island=1&dock=top');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        splash = Path(__file__).resolve().parents[1] / "desktop/dist/splash.js"
        subprocess.run(["node", "-e", script, str(splash)], check=True, timeout=10)

    def test_desktop_info_and_entry_rendering(self):
        info = avalon_native.desktop_info(8765, frameless=True)
        self.assertEqual(info["runtime"], "gtk3-webkit2-native")
        self.assertEqual(info["version"], "3.5.3")
        self.assertTrue(info["frameless"])
        self.assertEqual(info["theme"], "sanctuary-dark")
        self.assertEqual(info["relay_url"], "http://127.0.0.1:8765")
        self.assertTrue(info["island_supported"])
        self.assertTrue(info["pet_supported"])
        self.assertTrue(info["minimize_to_island"])
        self.assertTrue(info["backdrop_blur_supported"])
        self.assertFalse(avalon_native.desktop_info(8765, backdrop_blur_supported=False)["backdrop_blur_supported"])
        self.assertFalse(avalon_native.desktop_info(8765, auto_island_on_minimize=False)["minimize_to_island"])
        self.assertEqual(avalon_native.MAIN_BG_HEX, "#141418")
        self.assertEqual(avalon_native.color_scheme_bg_hex("dark"), "#141418")
        self.assertEqual(avalon_native.color_scheme_bg_hex("light"), "#ecedf2")
        self.assertEqual(avalon_native.color_scheme_bg_hex("LIGHT"), "#ecedf2")
        self.assertEqual(avalon_native.color_scheme_bg_hex(None), "#141418")
        self.assertEqual(avalon_native.color_scheme_bg_hex("unknown"), "#141418")

        entry = avalon_native.render_desktop_entry(
            PurePosixPath("/opt/avalon"), PurePosixPath("/opt/avalon/icon.png"), "/usr/bin/python3"
        )
        self.assertIn("StartupWMClass=avalon-desktop", entry)
        self.assertIn("Exec=/usr/bin/python3 \"/opt/avalon/desktop/avalon_native.py\"", entry)
        self.assertEqual(avalon_native.sanitize_view("RoundTable"), "roundtable")
        self.assertIsNone(avalon_native.sanitize_view("javascript:alert(1)"))

    def test_pet_url_cli_and_hit_rect_clamping(self):
        self.assertEqual(avalon_native.relay_pet_url(8765), "http://127.0.0.1:8765/?pet=1")
        self.assertEqual(avalon_native.relay_view_url(8765, pet=True), "http://127.0.0.1:8765/?pet=1")
        self.assertEqual(
            avalon_native.relay_view_url(8765, "roundtable", pet=True),
            "http://127.0.0.1:8765/?pet=1",
        )

        pet_args = avalon_native.parse_args(["--pet-only", "--port", "8765"])
        self.assertTrue(pet_args.pet_only)
        self.assertFalse(pet_args.no_minimize_island)
        self.assertEqual(pet_args.port, 8765)

        no_min_args = avalon_native.parse_args(["--no-minimize-island"])
        self.assertTrue(no_min_args.no_minimize_island)
        self.assertFalse(no_min_args.pet_only)

        # Normal bounding rect expanded by default pad=10
        self.assertEqual(avalon_native.compute_pet_hit_rect(42, 80, 196, 220), (32, 70, 216, 240))
        # Explicit zero pad keeps exact bounds
        self.assertEqual(avalon_native.compute_pet_hit_rect(42, 80, 196, 220, pad=0), (42, 80, 196, 220))
        # Negative & oversized inputs clamped strictly inside 280x368 stage
        self.assertEqual(avalon_native.compute_pet_hit_rect(-50, -30, 9999, 9999), (0, 0, 280, 368))
        # Zero / tiny corner rect enforces minimum usable 72x72 hitbox inside stage
        self.assertEqual(avalon_native.compute_pet_hit_rect(275, 363, 0, 0), (208, 296, 72, 72))
        # Off-stage positive & negative boxes stay safely clamped inside stage
        self.assertEqual(avalon_native.compute_pet_hit_rect(900, 900, 50, 50), (208, 296, 72, 72))
        self.assertEqual(avalon_native.compute_pet_hit_rect(-500, -500, 10, 10), (0, 0, 72, 72))
        # Non-finite / malformed values fall back safely
        rx, ry, rw, rh = avalon_native.compute_pet_hit_rect(float("nan"), float("inf"), None, "bad")
        self.assertTrue(0 <= rx < 280 and 0 <= ry < 368 and rw >= 72 and rh >= 72)
        self.assertTrue(rx + rw <= 280 and ry + rh <= 368)
        # Custom stage dimensions respected
        self.assertEqual(
            avalon_native.compute_pet_hit_rect(20, 30, 100, 120, stage_w=240, stage_h=260, pad=6),
            (14, 24, 112, 132),
        )

    def test_minimize_to_island_policy_helpers(self):
        # Auto-show on minimize / close-to-tray
        self.assertTrue(
            avalon_native.should_auto_show_island_on_minimize(
                auto_island_on_minimize=True,
                island_visible=False,
                quitting=False,
            )
        )
        self.assertFalse(
            avalon_native.should_auto_show_island_on_minimize(
                auto_island_on_minimize=False,
                island_visible=False,
                quitting=False,
            )
        )
        self.assertFalse(
            avalon_native.should_auto_show_island_on_minimize(
                auto_island_on_minimize=True,
                island_visible=True,
                quitting=False,
            )
        )
        self.assertFalse(
            avalon_native.should_auto_show_island_on_minimize(
                auto_island_on_minimize=True,
                island_visible=False,
                quitting=True,
            )
        )

        # Auto-hide on restore (only when not manually pinned)
        self.assertTrue(
            avalon_native.should_auto_hide_island_on_restore(
                island_visible=True,
                island_pinned=False,
                quitting=False,
            )
        )
        self.assertFalse(
            avalon_native.should_auto_hide_island_on_restore(
                island_visible=True,
                island_pinned=True,
                quitting=False,
            )
        )
        self.assertFalse(
            avalon_native.should_auto_hide_island_on_restore(
                island_visible=False,
                island_pinned=False,
                quitting=False,
            )
        )
        self.assertFalse(
            avalon_native.should_auto_hide_island_on_restore(
                island_visible=True,
                island_pinned=False,
                quitting=True,
            )
        )

    def test_tauri_v23_config_and_rust_parity(self):
        tauri_dir = Path(__file__).resolve().parent.parent / "desktop" / "src-tauri"
        conf = json.loads((tauri_dir / "tauri.conf.json").read_text(encoding="utf-8"))
        self.assertEqual(conf["version"], "3.5.3")
        windows = {win["label"]: win for win in conf["app"]["windows"]}
        self.assertEqual(windows["main"]["title"], "Avalon")
        self.assertTrue(windows["main"]["decorations"])
        self.assertFalse(windows["main"]["visible"])
        self.assertNotIn("theme", windows["main"])
        self.assertNotIn("backgroundColor", windows["main"])
        self.assertNotIn("backgroundColor", windows["quick-panel"])
        self.assertIn("dynamic-island", windows)
        self.assertTrue(windows["dynamic-island"]["transparent"])
        self.assertFalse(windows["dynamic-island"]["shadow"])
        self.assertIn("saber-pet", windows)
        pet_win = windows["saber-pet"]
        self.assertEqual(pet_win["url"], "index.html?pet=1")
        self.assertEqual((pet_win["width"], pet_win["height"]), (280, 368))
        self.assertTrue(pet_win["transparent"])
        self.assertFalse(pet_win["shadow"])
        self.assertTrue(pet_win["alwaysOnTop"])
        self.assertTrue(pet_win["skipTaskbar"])
        self.assertFalse(pet_win["decorations"])

        relay_rs = (tauri_dir / "src" / "relay.rs").read_text(encoding="utf-8")
        self.assertIn("pub fn relay_pet_url", relay_rs)
        self.assertIn('APP_VERSION: &str = "3.5.3"', relay_rs)

        lib_rs = (tauri_dir / "src" / "lib.rs").read_text(encoding="utf-8")
        self.assertIn('const PET_LABEL: &str = "saber-pet";', lib_rs)
        self.assertIn("fn toggle_saber_pet", lib_rs)
        self.assertIn("fn pet_start_drag", lib_rs)
        self.assertIn("auto_minimize_island", lib_rs)

    def test_tauri_v2_acl_bijection_clean_exit_and_splash_routing(self):
        desktop_dir = Path(__file__).resolve().parent.parent / "desktop"
        tauri_dir = desktop_dir / "src-tauri"
        lib_rs = (tauri_dir / "src" / "lib.rs").read_text(encoding="utf-8")
        build_rs = (tauri_dir / "build.rs").read_text(encoding="utf-8")
        cap = json.loads((tauri_dir / "capabilities" / "default.json").read_text(encoding="utf-8"))

        # 1. Exact 1:1 bijection between #[tauri::command], generate_handler![], build.rs AppManifest, and capabilities/default.json
        handler_match = re.search(r"tauri::generate_handler!\[(.*?)\]", lib_rs, re.S)
        self.assertIsNotNone(handler_match, "Missing tauri::generate_handler![] in lib.rs")
        handler_cmds = [tok.strip() for tok in handler_match.group(1).split(",") if tok.strip()]
        self.assertEqual(len(handler_cmds), len(set(handler_cmds)), "Duplicate commands in generate_handler![]")
        self.assertGreaterEqual(len(handler_cmds), 24)

        attr_cmds = re.findall(r"#\[tauri::command\]\s*(?:async\s+)?fn\s+([a-z0-9_]+)\s*\(", lib_rs)
        self.assertEqual(set(attr_cmds), set(handler_cmds), "#[tauri::command] fns must match generate_handler![]")

        build_cmds_match = re.search(r"const\s+APP_COMMANDS:\s*&\[&str\]\s*=\s*&\[(.*?)\];", build_rs, re.S)
        self.assertIsNotNone(build_cmds_match, "build.rs must define APP_COMMANDS for AppManifest")
        build_cmds = re.findall(r'"([a-z0-9_]+)"', build_cmds_match.group(1))
        self.assertEqual(build_cmds, handler_cmds, "build.rs APP_COMMANDS must match lib.rs generate_handler![]")
        self.assertIn("tauri_build::try_build", build_rs)
        self.assertIn("tauri_build::AppManifest::new().commands(APP_COMMANDS)", build_rs)

        # Hardened loopback ACL: narrowed from 20 wide-range origins (8765..8774) to the minimal default relay origins
        expected_remote_urls = [
            "http://127.0.0.1:8765/*",
            "http://localhost:8765/*",
        ]
        self.assertEqual(cap["remote"]["urls"], expected_remote_urls)
        self.assertNotIn("http://127.0.0.1:*/*", cap["remote"]["urls"])
        self.assertNotIn("http://localhost:*/*", cap["remote"]["urls"])
        for widened_port in range(8766, 8775):
            self.assertNotIn(f"http://127.0.0.1:{widened_port}/*", cap["remote"]["urls"])
            self.assertNotIn(f"http://localhost:{widened_port}/*", cap["remote"]["urls"])
        perms = cap["permissions"]
        self.assertIn("core:default", perms)
        self.assertIn("core:window:allow-start-dragging", perms)
        self.assertIn("notification:default", perms)

        expected_allow = {f"allow-{cmd.replace('_', '-')}" for cmd in handler_cmds}
        actual_allow = {p for p in perms if isinstance(p, str) and p.startswith("allow-")}
        self.assertEqual(actual_allow, expected_allow, "capabilities/default.json allow-* permissions must match all commands")

        # 2. Close-to-tray + auto floating side rail defaults, native theme & transparent overlay setup
        self.assertIn("auto_island_on_minimize: AtomicBool::new(true)", lib_rs)
        self.assertNotIn("auto_island_on_minimize: AtomicBool::new(false)", lib_rs)
        self.assertIn(
            'CheckMenuItemBuilder::with_id("auto_minimize_island", "最小化时自动浮出桌面灵动岛")\n            .checked(initial_prefs.auto_launch_island_on_minimize)',
            lib_rs,
        )
        self.assertIn("const TRANSPARENT_COLOR: Color = Color(0, 0, 0, 0);", lib_rs)
        self.assertIn("fn configure_transparent_overlay", lib_rs)
        self.assertIn("fn shutdown_app", lib_rs)
        self.assertIn("if window.label() == MAIN_LABEL {\n                    shutdown_app(app_handle);", lib_rs)
        self.assertIn("window.set_theme(Some(theme))", lib_rs)
        self.assertIn("resolve_startup_color_scheme(", lib_rs)
        self.assertIn("apply_color_scheme_to_windows(", lib_rs)
        self.assertNotIn("main_win.set_theme(Some(Theme::Dark))", lib_rs)
        self.assertNotIn("mark_quitting", lib_rs)
        self.assertIn("build_desktop_info(state.port(), state.auto_island_on_minimize())", lib_rs)
        self.assertIn("build_desktop_info(valid, state.auto_island_on_minimize())", lib_rs)

        relay_rs = (tauri_dir / "src" / "relay.rs").read_text(encoding="utf-8")
        self.assertIn("pub fn build_desktop_info(port: u16, minimize_to_island: bool) -> DesktopInfo", relay_rs)
        self.assertIn("frameless: false,", relay_rs)
        self.assertNotIn("frameless: true,", relay_rs)
        self.assertNotIn("minimize_to_island: true,", relay_rs)

        # 3. Splash overlay routing (?island=1 / ?pet=1) and transparent splash styling
        splash_js = (desktop_dir / "dist" / "splash.js").read_text(encoding="utf-8")
        splash_css = (desktop_dir / "dist" / "splash.css").read_text(encoding="utf-8")
        splash_html = (desktop_dir / "dist" / "index.html").read_text(encoding="utf-8")
        for token in (
            "params.get('island') === '1'",
            "params.get('pet') === '1'",
            "is-transparent-overlay",
            "/?island=1&dock=",
            "/?pet=1",
            "island_get_dock",
        ):
            self.assertIn(token, splash_js)
        self.assertIn("html.is-transparent-overlay", splash_css)
        self.assertIn("background: transparent !important;", splash_css)
        self.assertIn("Avalon v3.5.3", splash_html)
        self.assertIn("<title>Avalon</title>", splash_html)
        self.assertNotIn("style=", splash_html)

    def test_island_url_cli_and_hit_rect_clamping(self):
        self.assertEqual(avalon_native.relay_view_url(8765, island=True), "http://127.0.0.1:8765/?island=1")
        self.assertEqual(
            avalon_native.relay_view_url(8765, "roundtable", island=True),
            "http://127.0.0.1:8765/?island=1&view=roundtable",
        )
        self.assertEqual(
            avalon_native.relay_view_url(8765, "javascript:alert(1)", island=True),
            "http://127.0.0.1:8765/?island=1",
        )

        args = avalon_native.parse_args(["--island-only", "--port", "8765"])
        self.assertTrue(args.island_only)
        self.assertEqual(args.port, 8765)

        # Normal rect
        self.assertEqual(avalon_native.clamp_hit_rect(100, 6, 300, 54), (100, 6, 300, 54))
        # Negative & oversized inputs clamped within 520x420 stage
        self.assertEqual(avalon_native.clamp_hit_rect(-20, -10, 9999, 9999), (0, 0, 520, 420))
        # Zero / tiny dimensions enforce minimum usable hitbox
        self.assertEqual(avalon_native.clamp_hit_rect(510, 415, 0, 0), (472, 392, 48, 28))
        # Non-finite / malformed values fall back safely
        rx, ry, rw, rh = avalon_native.clamp_hit_rect(float("nan"), float("inf"), None, "bad")
        self.assertTrue(0 <= rx < 520 and 0 <= ry < 420 and rw >= 48 and rh >= 28)
        # Null window returns False cleanly without crashing
        self.assertFalse(avalon_native._apply_input_shape(None, 0, 0, 100, 40))

    def test_read_local_owner_token_rejects_symlink_and_loose_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = init(Path(tmp) / "relay", seed_demo=True)
            owner_id, token = avalon_native.read_local_owner_token(state)
            self.assertEqual(owner_id, "owner")
            self.assertTrue(token)

            tok_file = state / "tokens" / owner_id
            if os.name == "posix":
                os.chmod(tok_file, 0o644)
                self.assertEqual(avalon_native.read_local_owner_token(state), (None, None))
                os.chmod(tok_file, 0o600)
                self.assertEqual(avalon_native.read_local_owner_token(state)[0], owner_id)

                real = state / "tokens" / "real-tok"
                real.write_text(token + "\n", encoding="utf-8")
                os.chmod(real, 0o600)
                tok_file.unlink()
                tok_file.symlink_to(real)
                self.assertEqual(avalon_native.read_local_owner_token(state), (None, None))

    def test_bootstrap_loopback_session_exchanges_cookie_for_authenticated_api(self):
        with ExitStack() as stack:
            state = init(Path(stack.enter_context(tempfile.TemporaryDirectory())) / "relay", seed_demo=True)
            relay = stack.enter_context(Relay(("127.0.0.1", 0), state))
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(relay.shutdown)

            boot = avalon_native.bootstrap_loopback_session(relay.server_port, state_dir=state)
            self.assertTrue(boot["ok"], boot)
            self.assertEqual(boot["actor"], "owner")
            self.assertTrue(boot["cookie_value"])
            self.assertGreater(boot["max_age"], 0)

            conn = http.client.HTTPConnection("127.0.0.1", relay.server_port, timeout=5)
            stack.callback(conn.close)
            conn.request("GET", "/api/me", headers={"Cookie": f"relay_session={boot['cookie_value']}"})
            res = conn.getresponse()
            self.assertEqual(res.status, 200)
            payload = json.loads(res.read().decode("utf-8"))
            self.assertEqual(payload["id"], "owner")
            self.assertTrue(payload["is_owner"])

    def test_v24_dmabuf_policy_and_chrome_app_launcher(self):
        # Default safe on Linux unless opted in via AVALON_WEBKIT_DMABUF=1 or WEBKIT_DISABLE_DMABUF_RENDERER=0
        self.assertTrue(avalon_native.should_disable_webkit_dmabuf({}, plat="linux"))
        self.assertFalse(avalon_native.should_disable_webkit_dmabuf({"AVALON_WEBKIT_DMABUF": "1"}, plat="linux"))
        self.assertFalse(avalon_native.should_disable_webkit_dmabuf({"AVALON_WEBKIT_DMABUF": "true"}, plat="linux"))
        self.assertFalse(avalon_native.should_disable_webkit_dmabuf({"WEBKIT_DISABLE_DMABUF_RENDERER": "0"}, plat="linux"))
        self.assertFalse(avalon_native.should_disable_webkit_dmabuf({}, plat="darwin"))

        # Chrome --app command generation & CLI flag
        cmd = avalon_native.chrome_app_command(port=8765, view="roundtable", chrome_bin="/usr/bin/google-chrome")
        self.assertEqual(
            cmd,
            [
                "/usr/bin/google-chrome",
                "--app=http://127.0.0.1:8765/?view=roundtable",
                "--class=avalon-chrome-app",
            ],
        )
        # Malicious view sanitized cleanly
        safe_cmd = avalon_native.chrome_app_command(port=8765, view="javascript:alert(1)", chrome_bin="/usr/bin/chromium")
        self.assertEqual(
            safe_cmd,
            [
                "/usr/bin/chromium",
                "--app=http://127.0.0.1:8765/",
                "--class=avalon-chrome-app",
            ],
        )
        args = avalon_native.parse_args(["--chrome-app", "--port", "8765", "--view", "agents"])
        self.assertTrue(args.chrome_app)
        self.assertEqual(args.port, 8765)
        self.assertEqual(args.view, "agents")

    def test_v24_load_visibility_sync_respects_minimized_and_quick_panel(self):
        events = []

        class _FakeLoadEvent:
            STARTED = 1
            FINISHED = 2

        class _FakeWebKit2:
            LoadEvent = _FakeLoadEvent

        class _FakeWindow:
            def __init__(self, visible):
                self._visible = visible

            def get_visible(self):
                return self._visible

        class _FakeWebView:
            def __init__(self):
                self._cb = None

            def connect(self, signal_name, cb):
                self._cb = (signal_name, cb)

            def evaluate_javascript(self, script, *_args):
                events.append(script)

        app = object.__new__(avalon_native.AvalonNativeApp)
        app.WebKit2 = _FakeWebKit2
        app._main_iconified = True

        win = _FakeWindow(visible=False)
        view = _FakeWebView()
        app._bind_load_visibility_sync(win, view, check_iconified=True)
        self.assertEqual(view._cb[0], "load-changed")
        # Non-finished load events are ignored
        view._cb[1](view, _FakeLoadEvent.STARTED)
        self.assertEqual(events, [])
        # Finished while started minimized -> pauses WebView immediately
        view._cb[1](view, _FakeLoadEvent.FINISHED)
        self.assertEqual(events[-1], "window.__avalonSetWindowVisible && window.__avalonSetWindowVisible(false);")
        # Visible + de-iconified -> resumes WebView
        win._visible = True
        app._main_iconified = False
        view._cb[1](view, _FakeLoadEvent.FINISHED)
        self.assertEqual(events[-1], "window.__avalonSetWindowVisible && window.__avalonSetWindowVisible(true);")

    def test_single_instance_lock_and_replace_flag(self):
        args = avalon_native.parse_args(["--replace", "--port", "8765"])
        self.assertTrue(args.replace)
        if avalon_native.fcntl is None:
            return
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            fh1, pid1 = avalon_native.acquire_single_instance_lock(state, 8765, replace=False)
            self.assertIsNotNone(fh1)
            self.assertIsNone(pid1)
            try:
                # Second acquisition in same process via separate fd is rejected while locked
                fh2, pid2 = avalon_native.acquire_single_instance_lock(state, 8765, replace=False)
                self.assertIsNone(fh2)
                self.assertEqual(pid2, os.getpid())
            finally:
                fh1.close()
            # Re-acquiring succeeds cleanly once released
            fh3, pid3 = avalon_native.acquire_single_instance_lock(state, 8765, replace=False)
            self.assertIsNotNone(fh3)
            self.assertIsNone(pid3)
            fh3.close()


if __name__ == "__main__":
    unittest.main()
