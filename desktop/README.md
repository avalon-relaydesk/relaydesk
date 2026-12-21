# Avalon Desktop (`desktop/`)

Native desktop client for **Avalon RelayDesk** (`io.relaydesk.desktop`, v3.5.3) — built on **Tauri v2** (Rust + WKWebView on macOS / WebKitGTK on Linux / WebView2 on Windows, zero Electron overhead), plus a **zero-compile native Linux launcher** (`avalon_native.py`) for immediate GTK 3 + WebKit2 4.1 use.

## Features

- **Native Window & 3-Layer Sanctuary Palette (`dist/index.html`)**
  - Main window (`1360x860`, min `960x640`, dark `#141418` / light `#ecedf2`, unified title `"Avalon"`) resolves persisted `desktop-prefs.json` `color_scheme` and OS theme before showing (eliminating light-mode dark flashes), then connects automatically to the local loopback Avalon server (`http://127.0.0.1:8765`).
  - When the local relay is offline, shows a zero-CDN Avalon Starlight Sanctuary launcher with live health checks, 1-click local relay startup, loopback port configuration, and instant redirect once online.
  - Hidden auxiliary windows (`quick-panel`, `dynamic-island`, `saber-pet`) stay completely idle on cold start (zero background SSE / polling) and are navigated on demand only when summoned, with `window.__avalonSetWindowVisible(false/true)` visibility lifecycle hooks.
- **Draggable Top / Side-Dock Floating Dynamic Island (`?island=1`)**
  - Drag the floating island anywhere on screen: releasing within `96px` of the left or right monitor work-area edge automatically snaps it into a vertical side-dock capsule (`left` / `right`, expanding inward); releasing away from side edges snaps it back to `top`.
  - Respects multi-monitor coordinates and OS taskbars (`monitor.work_area()` on Tauri v2, `monitor.get_workarea()` on GTK 3).
  - Persists dock mode and vertical ratio atomically to `~/.config/avalon/island-layout.json` (`0600` permissions on Linux GTK 3) or `<app_config_dir>/island-layout.json` (Tauri v2).
  - On Windows WebView2, dynamically resizes and re-anchors the `dynamic-island` window between compact and expanded logical bounds flush against the active edge so the rest of the desktop remains click-through.
  - Both the island right-click menu and system tray menu expose dock switchers: `顶部停靠`, `左侧停靠`, `右侧停靠`, `重置回顶部居中`.
- **Saber Desktop Pet (`?pet=1`) & Minimize-to-Island**
  - Optional always-on-top transparent Saber desktop companion (`280x368`) with pointer drag and click-through input shaping.
  - Minimizing or closing the main window hides cleanly to the system tray and can automatically surface the floating Dynamic Island.
- **Native System Tray & Grouped Context Menus**
  - Left-clicking the system tray icon cleanly opens/focuses the main Avalon window (debounced; no competing click/double-click quick-panel flash). Right-clicking opens a concise grouped tray menu:
    - `打开 Avalon 星海工作台` & `快捷状态浮窗` (420x620 borderless popover at `/?view=allowances&compact=1`)
    - `切换桌面独立灵动岛` & `召唤 / 收起 Saber 桌面宠物`
    - Submenu `桌面伴侣与窗口设置`: `静默灵动岛`, `最小化时自动浮出桌面灵动岛`, `关闭时最小化到托盘` (default `false`, bidirectionally synced with main-window `desktop-prefs-ui.js` and `desktop-prefs.json`), plus `顶部停靠` / `左侧停靠` / `右侧停靠` / `重置回顶部居中`
    - Submenu `快速前往视图`: `圆桌与交接`, `团队协作`, `订阅额度`, `模型网关`, `Agent 生态`
    - `检查本机中继服务` (live probe + native OS notification) & `退出 Avalon`
- **Unified Native Bridge & Loopback-Only Security Boundary**
  - Both GTK 3 (`avalon_native.py` UserScript) and Tauri v2 (`web/native-bridge.js`) expose the same frozen `window.__AVALON_NATIVE__` facade (`focusMain`, `openView`, `summonDesktopPet`, `toggleDesktopIsland`, `getDesktopPrefs`, `setDesktopPrefs`, `setIslandHitRect`, `islandStartDrag`, `setIslandDock`, `resetIslandPosition`, `showIslandMenu`, `petStartDrag`, `setColorScheme`, `windowAction`, `quitApp`, `copyText`, `startRelay`).
  - On GTK 3, `set_javascript_can_access_clipboard(False)` stays enforced; `copyText(text)` uses a write-only native host handler.
  - Tauri v2 capability (`src-tauri/capabilities/default.json`) grants IPC permissions **only** to bundled local assets and `http://127.0.0.1:8765..8774/*` / `http://localhost:8765..8774/*`.
  - Release builds strictly disable `AVALON_DEV_REPO` and CWD ancestor traversal (`#[cfg(debug_assertions)]` dev-only) and prioritize packaged `resource_dir()`.
- **Windows Bundled Python Installers & ADR-05 Upgrade-Safe State Directory**
  - Official Windows NSIS (`.exe`) and WiX (`.msi`) releases bundle a pinned, SHA-256-verified embedded Python 3.13 runtime (`src-tauri/tauri.windows.conf.json` overlay mapping `bundled-python/**/*` to `python/`) with pre-installed `cryptography`, `PyNaCl`, `websockets`, and `tzdata` wheels so end users need zero system Python setup.
  - Whenever Avalon runs from a managed Windows installation directory (`resources/` or `Program Files`), local state automatically redirects to `%LOCALAPPDATA%\Avalon\.relay` so installer upgrades never wipe local ledgers, tokens, or pairing keys. See [src-tauri/ADR-05-NSIS-RELAY-GUARD.md](src-tauri/ADR-05-NSIS-RELAY-GUARD.md) and [src-tauri/nsis/preserve-relay-hooks.nsh](src-tauri/nsis/preserve-relay-hooks.nsh) for ACL boundaries and NSIS uninstaller preservation details.
- **macOS Native `.app` / `.dmg` Experience (`tauri.macos.conf.json`)**
  - Bundles a pinned, SHA-256-verified `astral-sh/python-build-standalone` CPython 3.13 runtime (`scripts/stage_macos_python.sh` -> `src-tauri/bundled-python/` -> `Avalon.app/Contents/Resources/python/`) with `cryptography`, `PyNaCl`, and `websockets` pre-installed for both Apple Silicon (`aarch64-apple-darwin`) and Intel (`x86_64-apple-darwin`).
  - Automatically redirects state and `desktop-prefs.json` from read-only `.app` bundles (`/Applications/`, `.app/Contents/Resources`, or Gatekeeper App Translocation paths) to `~/Library/Application Support/Avalon/.relay` (`0o700`), preventing `EROFS` crashes and preserving all ledgers/keys across `.dmg` upgrades.
  - Native macOS menu bar (`Avalon` / `编辑` / `窗口` with `PredefinedMenuItem` Undo/Redo/Cut/Copy/Paste/Select All so `Cmd+C/V/X/A/Z/Q/W/H/M` work reliably inside WKWebView), Dock `RunEvent::Reopen` window restoration even while the floating Dynamic Island or Saber Pet is visible, `visibleOnAllWorkspaces` Spaces pinning for overlays, CoreGraphics left-button drag tracking, monochrome `tray-template.png` (`icon_as_template(true)`) with left-click menu, Homebrew/user `PATH` injection, Unix process-group cleanup (`-pgid`), and `launchd` (`io.relaydesk.desktop`) autostart support.
- **Application icons and offline launcher**
  - `scripts/run_icons.mjs` runs `scripts/gen_icons.py` before Tauri development and packaging. It reads `../assets/brand/avalon/identity/logo/avalon.png` (1024×1024 RGB or RGBA) and writes PNG, Windows ICO and macOS ICNS files to `src-tauri/icons/`. Tauri embeds the 128px icon in its launch page. The macOS menu bar keeps a monochrome `tray-template.png`. The GTK launcher reads the source icon directly.
  - When the artwork is absent or `AVALON_FOSS_BRAND=1` is set, the generator and GTK launcher use the neutral handoff symbol. For a brand-free package, omit the source PNG before staging and regenerate the icons. The flag alone does not remove files from Tauri’s bundled resources.

---

## Option A: Launch Immediately on Linux (Zero Compile)

If your Ubuntu/Debian host already has runtime `Gtk 3.0`, `WebKit2 4.1`, and `AppIndicator3`/`AyatanaAppIndicator3` installed (no Rust or `-dev` C headers required):

```bash
# Launch the desktop window and system tray directly. No icon generation is required.
python3 desktop/avalon_native.py

# Optional: launch directly into the floating Dynamic Island
python3 desktop/avalon_native.py --island-only

# Optional: probe local relay health headlessly (JSON)
python3 desktop/avalon_native.py --check-health

# Optional: register desktop menu launcher (~/.local/share/applications/avalon.desktop)
python3 desktop/avalon_native.py --install-desktop
```

---

## Option B: Full Tauri v2 Build (macOS, Linux & Windows)

### 1. Prerequisites

#### All Platforms
- **Rust stable toolchain** (`>= 1.77.2`):
  ```bash
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal
  ```
- **Node.js 20+** and **npm**
- **Python 3.10+** with **Pillow** (`python3 -m pip install Pillow`) for icon generation

#### macOS 12+ (Apple Silicon & Intel · WKWebView)
- **Xcode Command Line Tools**:
  ```bash
  xcode-select --install
  ```
- Optional Homebrew Python (`brew install python@3.13`) for local icon generation; the packaged `.app` / `.dmg` bundles its own standalone Python 3.13 via `desktop/scripts/stage_macos_python.sh`.

#### Ubuntu 24.04 / Debian Linux (System C `-dev` Headers)
Ubuntu runtime libraries (`libwebkit2gtk-4.1-0`, `libgtk-3-0t64`, `libayatana-appindicator3-1`) are insufficient for compiling Rust crates that link WebKitGTK/GTK; install the `-dev` headers first:

```bash
sudo apt update && sudo apt install -y \
  libwebkit2gtk-4.1-dev \
  libgtk-3-dev \
  build-essential \
  curl \
  wget \
  file \
  libxdo-dev \
  libssl-dev \
  libayatana-appindicator3-dev \
  librsvg2-dev \
  patchelf
```

#### Windows 10 / 11 (WebView2)
- **Microsoft Edge WebView2 Runtime** (preinstalled on Windows 11 and modern Windows 10)
- **Visual Studio Build Tools** with **Desktop development with C++** workload

### 2. Development & Production Build

```bash
cd desktop

# Install Tauri CLI
npm install

# Generate icons locally into src-tauri/icons/
npm run icons

# Run Tauri v2 in development mode
npm run tauri:dev

# Build Linux AppImage / .deb or Windows .msi / .exe
npm run tauri:build

# Windows bundled-Python release build (after staging src-tauri/bundled-python/)
npx tauri build --config src-tauri/tauri.windows.conf.json --bundles nsis,msi

# macOS bundled-Python release build (.app + .dmg)
# Step 1: Stage pinned standalone Python 3.13 for your Mac architecture
./scripts/stage_macos_python.sh --arch aarch64-apple-darwin
# (For Intel Mac, use: ./scripts/stage_macos_python.sh --arch x86_64-apple-darwin)

# Step 2: Generate icons (Big Sur ic10 .icns + tray-template.png) and build .app / .dmg
npm run icons
npx tauri build --config src-tauri/tauri.macos.conf.json --bundles app,dmg
```

### 3. macOS Gatekeeper First-Launch & Ad-Hoc Signing

This source snapshot includes no signed DMG. For local tests, build from a reviewed checkout. Ad-hoc signing is for the machine where you created that build. For distribution, sign with a Developer ID, notarize the app and verify the downloaded copy. Keep Gatekeeper enabled and stop if macOS cannot verify the developer or integrity. See [Apple’s guidance](https://support.apple.com/en-us/102445).

### 4. Rust verification from clean source

Start in the repository root with an isolated Python 3.12 environment, Rust and the native prerequisites for your target. The source archive contains no private runtime. On Windows and macOS the resource mapping expects a local staging directory even for tests. Generate icons first. An empty directory is suitable for source tests only. For an installer, stage and verify the actual Python runtime for the target platform.

```sh
python -m pip install --only-binary=:all: --require-hashes -r requirements-release.lock
python desktop/scripts/gen_icons.py
python -c "from pathlib import Path; Path('desktop/src-tauri/bundled-python').mkdir(exist_ok=True)"
cargo test --locked --manifest-path desktop/src-tauri/Cargo.toml
cargo check --locked --bins --manifest-path desktop/src-tauri/Cargo.toml
```

The lockfile selects the Rust dependencies. Windows GNU toolchains need the matching GCC runtime archives on the MinGW linker search path. The DLL build disables automatic export of dependency internals on that target.

---

## Exposed Tauri IPC Commands

Available to bundled splash and `http://127.0.0.1:*` via `window.__TAURI__.core.invoke(...)` (or via `window.__AVALON_NATIVE__`):

| Command | Arguments | Returns |
| --- | --- | --- |
| `check_relay_health` | `{ port?: number }` | `{ ok, reachable, authenticated, host, port, url, status_code, latency_ms, state, message }` |
| `get_desktop_info` | `{}` | `{ runtime: "tauri-v2", os, arch, version: "3.5.3", relay_port, relay_url, frameless, theme, island_supported, pet_supported, minimize_to_island }` |
| `set_relay_port` | `{ port: number }` | Updated `DesktopInfo` (loopback `127.0.0.1` only) |
| `start_local_relay` | `{}` | `{ started, method, port, message }` |
| `open_quick_panel` | `{}` | `boolean` (shows and focuses 420x620 quick panel) |
| `toggle_quick_panel` | `{}` | `boolean` (new visibility state) |
| `toggle_dynamic_island` | `{}` | `boolean` (shows/hides floating Dynamic Island) |
| `island_start_drag` | `{}` | `void` (initiates native drag with debounced edge snap) |
| `island_set_dock` | `{ mode?: "top"\|"left"\|"right", dock?: string }` | Active dock mode (`"top"\|"left"\|"right"`) |
| `island_get_dock` | `{}` | Current persisted dock mode |
| `island_reset_position` | `{}` | `"top"` (resets to primary monitor top-center) |
| `set_island_hit_rect` | `{ x, y, w, h }` | `void` (updates hit bounds; dynamically resizes Windows WebView2 island) |
| `show_island_menu` | `{ x?: number, y?: number }` | `void` (opens native popup context menu on `dynamic-island`) |
| `toggle_saber_pet` | `{}` | `boolean` (shows/hides Saber desktop pet) |
| `pet_start_drag` | `{}` | `void` (initiates native drag on `saber-pet`) |
| `set_color_scheme` | `{ scheme: "dark"\|"light" }` | `void` (syncs native window background `#141418` / `#ecedf2`, window theme, and persists to `desktop-prefs.json`) |
| `get_desktop_prefs` / `set_desktop_prefs` | `{ prefs?: DesktopPrefsPatch }` | Current/updated `DesktopPrefs` (`island_enabled`, `island_quiet_mode`, `close_to_tray`, `auto_launch_island_on_minimize`, `color_scheme`) |
| `island_renderer_ready` | `{}` | `boolean` (zero-white-frame double-rAF reveal handshake for `dynamic-island`) |
| `set_island_ignore_cursor` | `{ ignore: boolean }` | `boolean` (dynamic click-through toggle with drag-safety guard) |
| `focus_main_window` | `{ view?: string }` | `void` (unminimizes, focuses, optionally navigates to allowlisted view) |
| `send_native_notification` | `{ title: string, body: string }` | `void` (dispatches native OS desktop notification) |
| `window_minimize` / `window_toggle_maximize` / `window_close` / `window_start_drag` | `{}` | `void` (frameless main window chrome controls) |
| `quit_app` | `{}` | `void` (stops managed relay subprocess and exits cleanly) |

## Environment Variables

- `AVALON_RELAY_PORT`: Override default local RelayDesk port (`8765`).
- `AVALON_HOME`: Optional path to the Avalon repository root when launching the desktop binary outside the repo directory (used by 1-click local relay startup).
- `AVALON_STATE_DIR`: Optional override for the `.relay` state directory path (defaults to `~/Library/Application Support/Avalon/.relay` for packaged macOS `.app` bundles and `%LOCALAPPDATA%\Avalon\.relay` for Windows installers).
- `AVALON_DISABLE_MACOS_AUTOSTART`: Set to `1` / `true` to skip automatic macOS `launchd` (`io.relaydesk.desktop`) LaunchAgent registration on desktop startup.
