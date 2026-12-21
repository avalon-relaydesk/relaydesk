mod relay;

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU16, AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
#[cfg(target_os = "windows")]
use tauri::LogicalSize;
#[cfg(target_os = "macos")]
use tauri::menu::{AboutMetadata, PredefinedMenuItem};
use tauri::{
    image::Image,
    menu::{
        CheckMenuItem, CheckMenuItemBuilder, Menu, MenuBuilder, MenuItemBuilder, SubmenuBuilder,
    },
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    window::Color,
    AppHandle, Emitter, Manager, PhysicalPosition, State, Theme, Url, WebviewWindow, WindowEvent,
};
use tauri_plugin_notification::NotificationExt;

use relay::{
    atomic_rename_with_retry, build_desktop_info, ensure_macos_autostart_with_resource,
    ensure_windows_autostart_with_resource, initial_relay_port, is_symlink_path,
    load_desktop_prefs_from_path, normalize_color_scheme, normalize_port, probe_relay,
    relay_base_url, relay_island_url_with_dock, relay_pet_url, relay_view_url,
    resolve_desktop_prefs_path, sanitize_island_dock, sanitize_view, save_desktop_prefs_to_path,
    should_auto_hide_island_on_restore, should_auto_show_island_on_minimize,
    should_reveal_island_on_fallback, should_reveal_island_on_ready,
    start_local_relay_service_with_resource, stop_spawned_relay, DesktopInfo, DesktopPrefs,
    DesktopPrefsPatch, RelayHealth, StartRelayResult, ISLAND_READY_FALLBACK_TIMEOUT_MS,
};

const APP_WINDOW_TITLE: &str = "Avalon";
const MAIN_LABEL: &str = "main";
const QUICK_PANEL_LABEL: &str = "quick-panel";
const ISLAND_LABEL: &str = "dynamic-island";
const PET_LABEL: &str = "saber-pet";
const TRAY_CLICK_DEBOUNCE_MS: u64 = 350;
static LAYOUT_TMP_SEQ: AtomicU64 = AtomicU64::new(0);
const ISLAND_STAGE_W: f64 = 520.0;
const ISLAND_STAGE_H: f64 = 420.0;
const ISLAND_EDGE_SNAP_THRESHOLD: f64 = 96.0;
const PET_STAGE_W: f64 = 280.0;
const PET_STAGE_H: f64 = 368.0;
const PET_MIN_HIT_W: f64 = 72.0;
const PET_MIN_HIT_H: f64 = 72.0;
const ISLAND_DRAG_SETTLE_MS: u64 = 180;
const ISLAND_DRAG_NO_MOVE_TIMEOUT_MS: u64 = 450;
const ISLAND_DRAG_MAX_MS: u64 = 15_000;
const ISLAND_CURSOR_POLL_MS: u64 = 50;
const ISLAND_CURSOR_HIT_PAD_PX: f64 = 4.0;

/// Static compiled-in allowlist of HTTPS hostnames permitted for `open_external_url`.
/// Prevents arbitrary `file://`, `cmd://`, `ms-msdt:`, UNC, or phishing domain launches.
const ALLOWED_EXTERNAL_HOSTS: &[&str] = &[
    "github.com",
    "docs.github.com",
    "openai.com",
    "platform.openai.com",
    "anthropic.com",
    "console.anthropic.com",
    "ai.google.dev",
    "aistudio.google.com",
    "deepseek.com",
    "platform.deepseek.com",
    "openrouter.ai",
    "siliconflow.cn",
    "siliconflow.com",
    "dash.cloudflare.com",
    "developers.cloudflare.com",
];

fn validate_external_https_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.len() > 2048 {
        return Err("External URL must be non-empty and <= 2048 bytes".to_string());
    }
    if trimmed.chars().any(|ch| ch.is_control() || ch.is_whitespace()) {
        return Err("External URL contains forbidden control or whitespace characters".to_string());
    }
    let parsed = Url::parse(trimmed).map_err(|err| format!("Invalid external URL: {err}"))?;
    if parsed.scheme() != "https" {
        return Err(format!("Blocked non-HTTPS URL scheme: {}", parsed.scheme()));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("External URL must not contain embedded credentials".to_string());
    }
    let Some(host) = parsed.host_str() else {
        return Err("External URL is missing a hostname".to_string());
    };
    let host_lower = host.to_ascii_lowercase();
    if !ALLOWED_EXTERNAL_HOSTS.contains(&host_lower.as_str()) {
        return Err(format!("Blocked non-allowlisted external domain: {host_lower}"));
    }
    Ok(parsed.to_string())
}

#[allow(dead_code)]
fn is_allowed_relay_origin(url: &Url, active_port: u16) -> bool {
    if url.scheme() != "http" {
        return false;
    }
    let Some(host) = url.host_str() else {
        return false;
    };
    let host_ok = host.eq_ignore_ascii_case("127.0.0.1") || host.eq_ignore_ascii_case("localhost");
    host_ok && url.port_or_known_default() == Some(active_port)
}

fn launch_validated_external_url(url: &str) -> Result<(), String> {
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let sys_root = std::env::var("SystemRoot")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "C:\\Windows".to_string());
        let rundll = PathBuf::from(sys_root).join("System32").join("rundll32.exe");
        std::process::Command::new(rundll)
            .args(["url.dll,FileProtocolHandler", url])
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|err| format!("Failed to open browser: {err}"))?;
        Ok(())
    }
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .arg(url)
            .spawn()
            .map_err(|err| format!("Failed to open browser: {err}"))?;
        Ok(())
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        std::process::Command::new("xdg-open")
            .arg(url)
            .spawn()
            .map_err(|err| format!("Failed to open browser: {err}"))?;
        Ok(())
    }
    #[cfg(not(any(target_os = "windows", unix)))]
    {
        let _ = url;
        Err("Opening external URLs is unsupported on this platform".to_string())
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
struct IslandLayout {
    dock: String,
    y_ratio: f64,
}

impl Default for IslandLayout {
    fn default() -> Self {
        Self {
            dock: "right".to_string(),
            y_ratio: 0.42,
        }
    }
}

#[derive(Debug, Clone, Copy)]
struct IslandHitRect {
    x: f64,
    y: f64,
    w: f64,
    h: f64,
}

impl Default for IslandHitRect {
    fn default() -> Self {
        Self {
            x: 110.0,
            y: 4.0,
            w: 300.0,
            h: 52.0,
        }
    }
}

#[allow(dead_code)]
#[derive(Debug, Clone, Copy, PartialEq)]
struct PetHitRect {
    x: f64,
    y: f64,
    w: f64,
    h: f64,
}

impl Default for PetHitRect {
    fn default() -> Self {
        Self {
            x: 42.0,
            y: 132.0,
            w: 196.0,
            h: 224.0,
        }
    }
}

#[derive(Clone)]
struct TrayMenuHandles {
    toggle_quick: CheckMenuItem<tauri::Wry>,
    toggle_island: CheckMenuItem<tauri::Wry>,
    island_quiet_mode: CheckMenuItem<tauri::Wry>,
    toggle_pet: CheckMenuItem<tauri::Wry>,
    dock_top: CheckMenuItem<tauri::Wry>,
    dock_left: CheckMenuItem<tauri::Wry>,
    dock_right: CheckMenuItem<tauri::Wry>,
    auto_minimize_island: CheckMenuItem<tauri::Wry>,
    close_to_tray: CheckMenuItem<tauri::Wry>,
}

struct DesktopState {
    started_at: Instant,
    relay_port: AtomicU16,
    target_view: Mutex<Option<&'static str>>,
    quitting: AtomicBool,
    auto_island_on_minimize: AtomicBool,
    island_pinned: AtomicBool,
    main_minimized: AtomicBool,
    island_dragging: AtomicBool,
    island_drag_worker_active: AtomicBool,
    island_snapping: AtomicBool,
    island_move_seq: AtomicU64,
    island_last_move_ms: AtomicU64,
    island_renderer_ready: AtomicBool,
    island_show_requested: AtomicBool,
    island_show_generation: AtomicU64,
    island_cursor_ignored: AtomicBool,
    island_cursor_watcher_active: AtomicBool,
    tray_last_click_ms: AtomicU64,
    desktop_prefs: Mutex<DesktopPrefs>,
    island_layout: Mutex<IslandLayout>,
    island_hit_rect: Mutex<IslandHitRect>,
    pet_hit_rect: Mutex<PetHitRect>,
    tray_handles: Mutex<Option<TrayMenuHandles>>,
    #[cfg(target_os = "windows")]
    island_last_logical_size: Mutex<Option<(f64, f64)>>,
}

impl DesktopState {
    fn new() -> Self {
        // The single-instance callback only receives later launches.
        let argv: Vec<String> = std::env::args_os()
            .map(|value| value.to_string_lossy().into_owned())
            .collect();
        Self {
            started_at: Instant::now(),
            relay_port: AtomicU16::new(initial_relay_port()),
            target_view: Mutex::new(relay::parse_single_instance_view(&argv)),
            quitting: AtomicBool::new(false),
            auto_island_on_minimize: AtomicBool::new(true),
            island_pinned: AtomicBool::new(false),
            main_minimized: AtomicBool::new(false),
            island_dragging: AtomicBool::new(false),
            island_drag_worker_active: AtomicBool::new(false),
            island_snapping: AtomicBool::new(false),
            island_move_seq: AtomicU64::new(0),
            island_last_move_ms: AtomicU64::new(0),
            island_renderer_ready: AtomicBool::new(false),
            island_show_requested: AtomicBool::new(false),
            island_show_generation: AtomicU64::new(0),
            island_cursor_ignored: AtomicBool::new(false),
            island_cursor_watcher_active: AtomicBool::new(false),
            tray_last_click_ms: AtomicU64::new(0),
            desktop_prefs: Mutex::new(DesktopPrefs::default()),
            island_layout: Mutex::new(IslandLayout::default()),
            island_hit_rect: Mutex::new(IslandHitRect::default()),
            pet_hit_rect: Mutex::new(PetHitRect::default()),
            tray_handles: Mutex::new(None),
            #[cfg(target_os = "windows")]
            island_last_logical_size: Mutex::new(None),
        }
    }

    fn uptime_ms(&self) -> u64 {
        self.started_at.elapsed().as_millis() as u64
    }

    fn port(&self) -> u16 {
        self.relay_port.load(Ordering::Relaxed)
    }

    fn set_port(&self, port: u16) {
        self.relay_port.store(port, Ordering::Relaxed);
    }

    fn is_quitting(&self) -> bool {
        self.quitting.load(Ordering::Relaxed)
    }

    fn begin_quitting(&self) -> bool {
        !self.quitting.swap(true, Ordering::SeqCst)
    }

    fn auto_island_on_minimize(&self) -> bool {
        self.auto_island_on_minimize.load(Ordering::Relaxed)
    }

    fn set_auto_island_on_minimize(&self, enabled: bool) {
        self.auto_island_on_minimize.store(enabled, Ordering::Relaxed);
    }

    fn is_island_pinned(&self) -> bool {
        self.island_pinned.load(Ordering::Relaxed)
    }

    fn set_island_pinned(&self, pinned: bool) {
        self.island_pinned.store(pinned, Ordering::Relaxed);
    }

    fn is_main_minimized(&self) -> bool {
        self.main_minimized.load(Ordering::Relaxed)
    }

    fn set_main_minimized(&self, minimized: bool) {
        self.main_minimized.store(minimized, Ordering::Relaxed);
    }

    fn is_island_dragging(&self) -> bool {
        self.island_dragging.load(Ordering::Acquire)
    }

    fn set_island_dragging(&self, dragging: bool) {
        self.island_dragging.store(dragging, Ordering::Release);
    }

    fn is_island_snapping(&self) -> bool {
        self.island_snapping.load(Ordering::Acquire)
    }

    fn set_island_snapping(&self, snapping: bool) {
        self.island_snapping.store(snapping, Ordering::Release);
    }

    fn bump_island_move_seq(&self) -> u64 {
        self.island_move_seq.fetch_add(1, Ordering::AcqRel) + 1
    }

    fn island_move_seq(&self) -> u64 {
        self.island_move_seq.load(Ordering::Acquire)
    }

    fn touch_island_move_time(&self) -> u64 {
        let now = self.uptime_ms();
        self.island_last_move_ms.store(now, Ordering::Release);
        now
    }

    fn island_last_move_ms(&self) -> u64 {
        self.island_last_move_ms.load(Ordering::Acquire)
    }

    fn try_claim_drag_watcher(&self) -> bool {
        self.island_drag_worker_active
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .is_ok()
    }

    fn release_drag_watcher(&self) {
        self.island_drag_worker_active.store(false, Ordering::Release);
    }

    fn is_island_renderer_ready(&self) -> bool {
        self.island_renderer_ready.load(Ordering::SeqCst)
    }

    fn set_island_renderer_ready(&self, ready: bool) {
        self.island_renderer_ready.store(ready, Ordering::SeqCst);
    }

    fn is_island_show_requested(&self) -> bool {
        self.island_show_requested.load(Ordering::SeqCst)
    }

    fn set_island_show_requested(&self, requested: bool) {
        self.island_show_requested.store(requested, Ordering::SeqCst);
    }

    fn bump_island_show_generation(&self) -> u64 {
        self.island_show_generation.fetch_add(1, Ordering::AcqRel) + 1
    }

    fn island_show_generation(&self) -> u64 {
        self.island_show_generation.load(Ordering::Acquire)
    }

    fn is_island_cursor_ignored(&self) -> bool {
        self.island_cursor_ignored.load(Ordering::Acquire)
    }

    fn set_island_cursor_ignored(&self, ignored: bool) {
        self.island_cursor_ignored.store(ignored, Ordering::Release);
    }

    fn try_claim_cursor_watcher(&self) -> bool {
        self.island_cursor_watcher_active
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .is_ok()
    }

    fn release_cursor_watcher(&self) {
        self.island_cursor_watcher_active
            .store(false, Ordering::Release);
    }

    fn claim_tray_click(&self) -> bool {
        let now = self.uptime_ms().max(1);
        let prev = self.tray_last_click_ms.load(Ordering::Acquire);
        if prev != 0 && now.saturating_sub(prev) < TRAY_CLICK_DEBOUNCE_MS {
            return false;
        }
        self.tray_last_click_ms.store(now, Ordering::Release);
        true
    }

    fn desktop_prefs(&self) -> DesktopPrefs {
        self.desktop_prefs
            .lock()
            .map(|guard| guard.clone())
            .unwrap_or_default()
    }

    fn set_desktop_prefs(&self, prefs: DesktopPrefs) {
        self.auto_island_on_minimize
            .store(prefs.auto_launch_island_on_minimize, Ordering::Relaxed);
        if let Ok(mut guard) = self.desktop_prefs.lock() {
            *guard = prefs;
        }
    }

    fn close_to_tray(&self) -> bool {
        self.desktop_prefs().close_to_tray
    }

    fn island_layout(&self) -> IslandLayout {
        self.island_layout
            .lock()
            .map(|guard| guard.clone())
            .unwrap_or_default()
    }

    fn set_island_layout(&self, layout: IslandLayout) {
        if let Ok(mut guard) = self.island_layout.lock() {
            *guard = layout;
        }
    }

    fn island_dock(&self) -> String {
        self.island_layout().dock
    }

    fn island_hit_rect(&self) -> IslandHitRect {
        self.island_hit_rect
            .lock()
            .map(|guard| *guard)
            .unwrap_or_default()
    }

    fn set_island_hit_rect(&self, rect: IslandHitRect) {
        if let Ok(mut guard) = self.island_hit_rect.lock() {
            *guard = rect;
        }
    }

    #[allow(dead_code)]
    fn pet_hit_rect(&self) -> PetHitRect {
        self.pet_hit_rect
            .lock()
            .map(|guard| *guard)
            .unwrap_or_default()
    }

    fn set_pet_hit_rect(&self, rect: PetHitRect) {
        if let Ok(mut guard) = self.pet_hit_rect.lock() {
            *guard = rect;
        }
    }

    fn set_tray_handles(&self, handles: TrayMenuHandles) {
        if let Ok(mut guard) = self.tray_handles.lock() {
            *guard = Some(handles);
        }
    }

    fn tray_handles(&self) -> Option<TrayMenuHandles> {
        self.tray_handles
            .lock()
            .ok()
            .and_then(|guard| guard.clone())
    }

    #[cfg(target_os = "windows")]
    fn island_last_logical_size(&self) -> Option<(f64, f64)> {
        self.island_last_logical_size
            .lock()
            .ok()
            .and_then(|guard| *guard)
    }

    #[cfg(target_os = "windows")]
    fn set_island_last_logical_size(&self, size: Option<(f64, f64)>) {
        if let Ok(mut guard) = self.island_last_logical_size.lock() {
            *guard = size;
        }
    }
}

/// RAII defer guard that guarantees island_dragging and watcher lock are always released.
struct IslandDragGuard<'a> {
    state: &'a DesktopState,
}

impl Drop for IslandDragGuard<'_> {
    fn drop(&mut self) {
        self.state.set_island_dragging(false);
        self.state.release_drag_watcher();
    }
}

/// RAII defer guard that guarantees island_snapping is always cleared on scope exit.
struct IslandSnapGuard<'a> {
    state: &'a DesktopState,
}

impl<'a> IslandSnapGuard<'a> {
    fn enter(state: &'a DesktopState) -> Self {
        state.set_island_snapping(true);
        Self { state }
    }
}

impl Drop for IslandSnapGuard<'_> {
    fn drop(&mut self) {
        self.state.set_island_snapping(false);
    }
}

/// RAII defer guard that guarantees island_cursor_watcher_active is always released.
struct IslandCursorWatcherGuard<'a> {
    state: &'a DesktopState,
}

impl Drop for IslandCursorWatcherGuard<'_> {
    fn drop(&mut self) {
        self.state.release_cursor_watcher();
    }
}

fn is_cursor_inside_island_hit_zone(
    cursor_x: f64,
    cursor_y: f64,
    win_x: i32,
    win_y: i32,
    win_w: u32,
    win_h: u32,
    hit_rect: IslandHitRect,
    scale: f64,
    tight_window_bounds: bool,
) -> bool {
    if !cursor_x.is_finite() || !cursor_y.is_finite() || win_w == 0 || win_h == 0 {
        return false;
    }
    let s = if scale.is_finite() && scale > 0.0 {
        scale
    } else {
        1.0
    };
    let pad = ISLAND_CURSOR_HIT_PAD_PX * s;
    let wx = win_x as f64;
    let wy = win_y as f64;
    let ww = win_w as f64;
    let wh = win_h as f64;
    let (left, top, right, bottom) = if tight_window_bounds {
        (wx - pad, wy - pad, wx + ww + pad, wy + wh + pad)
    } else {
        let hx = (hit_rect.x * s).clamp(0.0, ww);
        let hy = (hit_rect.y * s).clamp(0.0, wh);
        let hw = (hit_rect.w * s).clamp(1.0, (ww - hx).max(1.0));
        let hh = (hit_rect.h * s).clamp(1.0, (wh - hy).max(1.0));
        (
            wx + hx - pad,
            wy + hy - pad,
            wx + hx + hw + pad,
            wy + hy + hh + pad,
        )
    };
    cursor_x >= left && cursor_x <= right && cursor_y >= top && cursor_y <= bottom
}

fn ensure_island_cursor_watcher(app: AppHandle) {
    {
        let state = app.state::<DesktopState>();
        if state.is_quitting() || !state.is_island_cursor_ignored() {
            return;
        }
        if !state.try_claim_cursor_watcher() {
            return;
        }
    }
    let app_for_thread = app.clone();
    let spawn_res = std::thread::Builder::new()
        .name("avalon-island-cursor-watch".to_string())
        .spawn(move || {
            let st = app_for_thread.state::<DesktopState>();
            let _guard = IslandCursorWatcherGuard { state: &st };

            loop {
                if st.is_quitting() || !st.is_island_cursor_ignored() {
                    break;
                }
                let Some(window) = app_for_thread.get_webview_window(ISLAND_LABEL) else {
                    st.set_island_cursor_ignored(false);
                    break;
                };
                if !window.is_visible().unwrap_or(false) || st.is_island_dragging() {
                    let _ = window.set_ignore_cursor_events(false);
                    st.set_island_cursor_ignored(false);
                    break;
                }
                if let (Ok(cursor), Ok(pos), Ok(size)) = (
                    window.cursor_position(),
                    window.outer_position(),
                    window.outer_size(),
                ) {
                    let scale = window.scale_factor().unwrap_or(1.0);
                    let hit_rect = st.island_hit_rect();
                    if is_cursor_inside_island_hit_zone(
                        cursor.x,
                        cursor.y,
                        pos.x,
                        pos.y,
                        size.width,
                        size.height,
                        hit_rect,
                        scale,
                        cfg!(target_os = "windows"),
                    ) {
                        let _ = window.set_ignore_cursor_events(false);
                        st.set_island_cursor_ignored(false);
                        break;
                    }
                }
                std::thread::sleep(Duration::from_millis(ISLAND_CURSOR_POLL_MS));
            }
        });
    if spawn_res.is_err() {
        let state = app.state::<DesktopState>();
        state.release_cursor_watcher();
        if let Some(window) = app.get_webview_window(ISLAND_LABEL) {
            let _ = window.set_ignore_cursor_events(false);
        }
        state.set_island_cursor_ignored(false);
    }
}

#[cfg(target_os = "windows")]
fn is_primary_mouse_button_down() -> bool {
    #[link(name = "user32")]
    extern "system" {
        fn GetAsyncKeyState(v_key: i32) -> i16;
    }
    const VK_LBUTTON: i32 = 0x01;
    // SAFETY: GetAsyncKeyState is a thread-safe Win32 query taking a virtual-key code.
    let key_state = unsafe { GetAsyncKeyState(VK_LBUTTON) };
    (key_state as u16 & 0x8000) != 0
}

#[cfg(target_os = "macos")]
fn is_primary_mouse_button_down() -> bool {
    #[link(name = "CoreGraphics", kind = "framework")]
    extern "C" {
        fn CGEventSourceButtonState(state_id: i32, button: u32) -> bool;
    }
    const K_CG_EVENT_SOURCE_STATE_COMBINED_SESSION_STATE: i32 = 0;
    const K_CG_MOUSE_BUTTON_LEFT: u32 = 0;
    // SAFETY: CGEventSourceButtonState is a thread-safe read-only CoreGraphics query.
    unsafe {
        CGEventSourceButtonState(
            K_CG_EVENT_SOURCE_STATE_COMBINED_SESSION_STATE,
            K_CG_MOUSE_BUTTON_LEFT,
        )
    }
}

#[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
fn is_primary_mouse_button_down() -> bool {
    false
}

fn sync_tray_menu_states(app: &AppHandle) {
    let state = app.state::<DesktopState>();
    let Some(handles) = state.tray_handles() else {
        return;
    };
    let quick_visible = app
        .get_webview_window(QUICK_PANEL_LABEL)
        .and_then(|win| win.is_visible().ok())
        .unwrap_or(false);
    let island_visible = app
        .get_webview_window(ISLAND_LABEL)
        .and_then(|win| win.is_visible().ok())
        .unwrap_or(false);
    let pet_visible = app
        .get_webview_window(PET_LABEL)
        .and_then(|win| win.is_visible().ok())
        .unwrap_or(false);
    let dock = state.island_dock();
    let prefs = state.desktop_prefs();
    let auto_min = state.auto_island_on_minimize();

    let _ = handles.toggle_quick.set_checked(quick_visible);
    let _ = handles.toggle_island.set_checked(island_visible);
    let _ = handles.island_quiet_mode.set_checked(prefs.island_quiet_mode);
    let _ = handles.toggle_pet.set_checked(pet_visible);
    let _ = handles.dock_top.set_checked(dock == "top");
    let _ = handles.dock_left.set_checked(dock == "left");
    let _ = handles.dock_right.set_checked(dock == "right");
    let _ = handles.auto_minimize_island.set_checked(auto_min);
    let _ = handles.close_to_tray.set_checked(prefs.close_to_tray);
}

fn sanitize_y_ratio(raw: f64) -> f64 {
    if raw.is_finite() {
        raw.clamp(0.0, 1.0)
    } else {
        0.5
    }
}

fn compute_pet_hit_rect(x: f64, y: f64, w: Option<f64>, h: Option<f64>) -> PetHitRect {
    let default_rect = PetHitRect::default();
    let pad = 10.0;
    let fx = if x.is_finite() { x } else { default_rect.x };
    let fy = if y.is_finite() { y } else { default_rect.y };
    let fw = w
        .filter(|v| v.is_finite())
        .map(|v| v.max(0.0))
        .unwrap_or(default_rect.w);
    let fh = h
        .filter(|v| v.is_finite())
        .map(|v| v.max(0.0))
        .unwrap_or(default_rect.h);

    let mut left = (fx - pad).floor().clamp(0.0, PET_STAGE_W - PET_MIN_HIT_W);
    let mut top = (fy - pad).floor().clamp(0.0, PET_STAGE_H - PET_MIN_HIT_H);
    let right = (fx + fw + pad).ceil().min(PET_STAGE_W);
    let bottom = (fy + fh + pad).ceil().min(PET_STAGE_H);

    let rw = (right - left).clamp(PET_MIN_HIT_W, PET_STAGE_W);
    let rh = (bottom - top).clamp(PET_MIN_HIT_H, PET_STAGE_H);
    if left + rw > PET_STAGE_W {
        left = (PET_STAGE_W - rw).max(0.0);
    }
    if top + rh > PET_STAGE_H {
        top = (PET_STAGE_H - rh).max(0.0);
    }

    PetHitRect {
        x: left,
        y: top,
        w: rw,
        h: rh,
    }
}

fn island_layout_path(app: &AppHandle) -> Option<PathBuf> {
    app.path()
        .app_config_dir()
        .ok()
        .map(|dir| dir.join("island-layout.json"))
}

fn load_island_layout_from_disk(app: &AppHandle) -> IslandLayout {
    let Some(path) = island_layout_path(app) else {
        return IslandLayout::default();
    };
    if let Ok(meta) = fs::symlink_metadata(&path) {
        if meta.file_type().is_symlink() {
            return IslandLayout::default();
        }
    }
    let Ok(raw) = fs::read_to_string(&path) else {
        return IslandLayout::default();
    };
    let Ok(parsed) = serde_json::from_str::<IslandLayout>(&raw) else {
        return IslandLayout::default();
    };
    IslandLayout {
        dock: sanitize_island_dock(Some(&parsed.dock)).to_string(),
        y_ratio: sanitize_y_ratio(parsed.y_ratio),
    }
}

fn save_island_layout_to_disk(app: &AppHandle, layout: &IslandLayout) {
    let Some(path) = island_layout_path(app) else {
        return;
    };
    if let Some(parent) = path.parent() {
        if is_symlink_path(parent) {
            return;
        }
        let _ = fs::create_dir_all(parent);
    }
    if is_symlink_path(&path) {
        return;
    }
    let clean = IslandLayout {
        dock: sanitize_island_dock(Some(&layout.dock)).to_string(),
        y_ratio: sanitize_y_ratio(layout.y_ratio),
    };
    if let Ok(text) = serde_json::to_string_pretty(&clean) {
        let payload = format!("{text}\n");
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let seq = LAYOUT_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let tmp = path.with_file_name(format!(
            "island-layout.{}.{}.{}.tmp",
            std::process::id(),
            stamp,
            seq
        ));
        if is_symlink_path(&tmp) {
            return;
        }
        let write_ok = match OpenOptions::new().write(true).create_new(true).open(&tmp) {
            Ok(mut file) => {
                let res = file.write_all(payload.as_bytes()).is_ok();
                if res {
                    let _ = file.sync_all();
                }
                res
            }
            Err(_) => false,
        };
        if write_ok {
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600));
            }
            if is_symlink_path(&path) || atomic_rename_with_retry(&tmp, &path).is_err() {
                let _ = fs::remove_file(&tmp);
            }
        } else {
            let _ = fs::remove_file(&tmp);
        }
    }
}

fn load_desktop_prefs_for_app(app: &AppHandle) -> DesktopPrefs {
    let resource_dir = app.path().resource_dir().ok();
    let config_dir = app.path().app_config_dir().ok();
    let Some(path) = resolve_desktop_prefs_path(resource_dir.as_deref(), config_dir.as_deref())
    else {
        return DesktopPrefs::default();
    };
    load_desktop_prefs_from_path(&path)
}

fn save_desktop_prefs_for_app(app: &AppHandle, prefs: &DesktopPrefs) -> Result<(), String> {
    let resource_dir = app.path().resource_dir().ok();
    let config_dir = app.path().app_config_dir().ok();
    let Some(path) = resolve_desktop_prefs_path(resource_dir.as_deref(), config_dir.as_deref())
    else {
        return Err("未能定位桌面偏好配置路径".to_string());
    };
    save_desktop_prefs_to_path(&path, prefs)
}

fn notify_window_visibility(window: &WebviewWindow, visible: bool) {
    let flag = if visible { "true" } else { "false" };
    let script = format!(
        "window.__avalonSetWindowVisible && window.__avalonSetWindowVisible({flag});"
    );
    let _ = window.eval(&script);
}

fn notify_window_visibility_by_label(app: &AppHandle, label: &str, visible: bool) {
    if let Some(webview) = app.get_webview_window(label) {
        notify_window_visibility(&webview, visible);
    }
}

fn resolve_startup_color_scheme(
    saved: Option<&str>,
    system_theme: Option<Theme>,
) -> &'static str {
    if let Some(clean) = normalize_color_scheme(saved) {
        if clean == "light" {
            return "light";
        }
        return "dark";
    }
    match system_theme {
        Some(Theme::Light) => "light",
        _ => "dark",
    }
}

fn apply_color_scheme_to_windows(app: &AppHandle, scheme: &str) {
    let is_light = scheme.trim().eq_ignore_ascii_case("light");
    let color = if is_light {
        Color(0xec, 0xed, 0xf2, 0xff)
    } else {
        Color(0x14, 0x14, 0x18, 0xff)
    };
    let theme = if is_light { Theme::Light } else { Theme::Dark };
    for label in [MAIN_LABEL, QUICK_PANEL_LABEL] {
        if let Some(window) = app.get_webview_window(label) {
            let _ = window.set_background_color(Some(color));
            let _ = window.set_theme(Some(theme));
        }
    }
}

fn notify_desktop_prefs_js(window: &WebviewWindow, prefs: &DesktopPrefs) {
    if let Ok(json_str) = serde_json::to_string(prefs) {
        let script = format!(
            "window.__avalonApplyDesktopPrefs && window.__avalonApplyDesktopPrefs({json_str});"
        );
        let _ = window.eval(&script);
    }
}

fn broadcast_desktop_prefs(app: &AppHandle, prefs: &DesktopPrefs) {
    let _ = app.emit("avalon://desktop-prefs", prefs);
    for label in [MAIN_LABEL, ISLAND_LABEL] {
        if let Some(win) = app.get_webview_window(label) {
            notify_desktop_prefs_js(&win, prefs);
        }
    }
}

fn update_desktop_prefs_internal(
    app: &AppHandle,
    patch: &DesktopPrefsPatch,
) -> Result<DesktopPrefs, String> {
    let state = app.state::<DesktopState>();
    let prev = state.desktop_prefs();
    let mut next = prev.clone();
    next.apply_patch(patch);
    if next == prev {
        return Ok(next);
    }
    save_desktop_prefs_for_app(app, &next)?;
    state.set_desktop_prefs(next.clone());
    broadcast_desktop_prefs(app, &next);
    sync_tray_menu_states(app);
    Ok(next)
}

fn resolve_window_work_area(
    window: &WebviewWindow,
    prefer_primary: bool,
) -> Option<(i32, i32, i32, i32, f64)> {
    let monitor = if !prefer_primary {
        window
            .current_monitor()
            .ok()
            .flatten()
            .or_else(|| window.primary_monitor().ok().flatten())
    } else {
        window.primary_monitor().ok().flatten()
    }?;
    let work = monitor.work_area();
    Some((
        work.position.x,
        work.position.y,
        work.size.width as i32,
        work.size.height as i32,
        monitor.scale_factor(),
    ))
}

fn compute_island_target_pos(
    dock: &str,
    y_ratio: f64,
    work_area: (i32, i32, i32, i32),
    win_w: i32,
    win_h: i32,
    scale: f64,
) -> (i32, i32) {
    let (gx, gy, gw, gh) = work_area;
    let ratio = sanitize_y_ratio(y_ratio);
    let top_margin = (6.0 * scale.max(0.5)).round() as i32;
    match sanitize_island_dock(Some(dock)) {
        "left" => {
            let max_span = (gh - win_h).max(0);
            let y = gy + ((max_span as f64) * ratio).round() as i32;
            (gx, y.clamp(gy, gy + max_span))
        }
        "right" => {
            let max_span = (gh - win_h).max(0);
            let y = gy + ((max_span as f64) * ratio).round() as i32;
            (gx + (gw - win_w).max(0), y.clamp(gy, gy + max_span))
        }
        _ => {
            let x = gx + ((gw - win_w) / 2).max(0);
            let y = if gh > win_h + top_margin {
                gy + top_margin
            } else {
                gy
            };
            (x, y)
        }
    }
}

fn compute_island_snap_layout(
    win_x: i32,
    win_y: i32,
    win_w: i32,
    win_h: i32,
    hit_rect: IslandHitRect,
    work_area: (i32, i32, i32, i32),
    scale: f64,
    prev_y_ratio: f64,
) -> (IslandLayout, i32, i32) {
    let (gx, gy, gw, gh) = work_area;
    let s = scale.max(0.5);
    let hx_phys = (hit_rect.x * s).clamp(0.0, win_w.max(1) as f64);
    let hy_phys = (hit_rect.y * s).clamp(0.0, win_h.max(1) as f64);
    let hw_phys = (hit_rect.w * s).clamp(1.0, (win_w.max(1) as f64 - hx_phys).max(1.0));
    let hh_phys = (hit_rect.h * s).clamp(1.0, (win_h.max(1) as f64 - hy_phys).max(1.0));

    let cx = win_x as f64 + hx_phys + hw_phys / 2.0;
    let cy = win_y as f64 + hy_phys + hh_phys / 2.0;
    let edge_px = ISLAND_EDGE_SNAP_THRESHOLD * s;

    // Use the visible edge, not a centre-only 96px strip. A large rail
    // previously had just a few pixels of usable drop area on either side.
    let left_gap = win_x as f64 + hx_phys - gx as f64;
    let right_gap = (gx + gw) as f64 - (win_x as f64 + hx_phys + hw_phys);
    let dock = if left_gap.min(right_gap) <= edge_px {
        if left_gap < right_gap { "left" } else { "right" }
    } else if hw_phys <= 190.0 * s && hh_phys >= 110.0 * s
        && win_y as f64 + hy_phys > gy as f64 + edge_px
    {
        // A side rail dropped away from the top belongs on the nearer side.
        if cx < gx as f64 + gw as f64 * 0.5 { "left" } else { "right" }
    } else {
        "top"
    };

    let y_ratio = if dock == "left" || dock == "right" {
        let max_span = (gh - win_h).max(0);
        if max_span > 0 {
            let raw_y = cy - (win_h as f64) / 2.0;
            let clamped = raw_y.clamp(gy as f64, (gy + max_span) as f64);
            sanitize_y_ratio((clamped - gy as f64) / max_span as f64)
        } else {
            0.5
        }
    } else {
        sanitize_y_ratio(prev_y_ratio)
    };

    let (target_x, target_y) = compute_island_target_pos(dock, y_ratio, work_area, win_w, win_h, s);
    (
        IslandLayout {
            dock: dock.to_string(),
            y_ratio,
        },
        target_x,
        target_y,
    )
}

#[allow(dead_code)]
fn compute_windows_island_logical_size(
    dock: &str,
    w: f64,
    h: f64,
    expanded: Option<bool>,
) -> (f64, f64) {
    if expanded == Some(true) {
        return (ISLAND_STAGE_W, ISLAND_STAGE_H);
    }
    match sanitize_island_dock(Some(dock)) {
        "left" | "right" => {
            if expanded.is_none() && (h >= 340.0 || w > 220.0) {
                (ISLAND_STAGE_W, ISLAND_STAGE_H)
            } else {
                (w.clamp(68.0, 176.0), h.clamp(140.0, 320.0))
            }
        }
        _ => {
            if w <= 190.0 && h >= 110.0 {
                (w.clamp(106.0, 176.0), h.clamp(140.0, 320.0))
            } else if expanded.is_none() && (h >= 84.0 || w > 420.0) {
                (ISLAND_STAGE_W, ISLAND_STAGE_H)
            } else {
                (w.clamp(240.0, 420.0), 92.0)
            }
        }
    }
}

#[derive(Debug, Clone, Serialize)]
struct NavigateEvent {
    view: Option<String>,
    url: String,
    reachable: bool,
}

fn send_os_notification(app: &AppHandle, title: &str, body: &str) -> Result<(), String> {
    let clean_title: String = title.trim().chars().take(120).collect();
    let clean_body: String = body.trim().chars().take(360).collect();
    if clean_title.is_empty() && clean_body.is_empty() {
        return Err("通知标题和内容不能同时为空".to_string());
    }

    let final_title = if clean_title.is_empty() {
        "Avalon".to_string()
    } else {
        clean_title
    };

    app.notification()
        .builder()
        .title(&final_title)
        .body(&clean_body)
        .show()
        .map_err(|err| format!("发送桌面通知失败：{err}"))
}

const TRANSPARENT_COLOR: Color = Color(0, 0, 0, 0);

fn configure_transparent_overlay(window: &WebviewWindow) {
    let _ = window.set_background_color(Some(TRANSPARENT_COLOR));
}

fn shutdown_app(app: &AppHandle) {
    let state = app.state::<DesktopState>();
    if !state.begin_quitting() {
        return;
    }
    state.set_island_pinned(false);
    state.set_island_dragging(false);
    state.set_island_show_requested(false);
    state.bump_island_show_generation();
    for label in [QUICK_PANEL_LABEL, ISLAND_LABEL, PET_LABEL] {
        if let Some(win) = app.get_webview_window(label) {
            notify_window_visibility(&win, false);
            let _ = win.hide();
        }
    }
    sync_tray_menu_states(app);
    stop_spawned_relay();
    app.exit(0);
}

fn show_and_focus(window: &WebviewWindow) -> Result<(), String> {
    let _ = window.unminimize();
    #[cfg(target_os = "windows")]
    let should_pulse_topmost =
        window.label() == MAIN_LABEL && !window.is_always_on_top().unwrap_or(false);
    #[cfg(target_os = "windows")]
    if should_pulse_topmost {
        let _ = window.set_always_on_top(true);
    }
    let show_res = window
        .show()
        .map_err(|err| format!("显示窗口失败：{err}"));
    let focus_res = if show_res.is_ok() {
        window
            .set_focus()
            .map_err(|err| format!("聚焦窗口失败：{err}"))
    } else {
        Ok(())
    };
    #[cfg(target_os = "windows")]
    if should_pulse_topmost {
        let _ = window.set_always_on_top(false);
    }
    show_res?;
    focus_res?;
    Ok(())
}

fn position_quick_panel(window: &WebviewWindow) {
    if let Some((gx, gy, gw, _gh, scale)) = resolve_window_work_area(window, true) {
        let win_size = window.outer_size().ok();
        let panel_w = win_size
            .map(|s| s.width as i32)
            .unwrap_or((420.0 * scale.max(0.5)).round() as i32);
        let x = (gx + gw - panel_w - (20.0 * scale.max(0.5)).round() as i32).max(gx + 12);
        let top_offset = if cfg!(target_os = "macos") { 10.0 } else { 44.0 };
        let y = gy + (top_offset * scale.max(0.5)).round() as i32;
        let _ = window.set_position(PhysicalPosition::new(x, y));
    }
}

fn navigate_if_changed(window: &WebviewWindow, target_url: &str) -> Result<(), String> {
    let parsed = Url::parse(target_url).map_err(|err| format!("无效目标地址：{err}"))?;
    let already_there = window
        .url()
        .ok()
        .map(|current| current.as_str() == parsed.as_str())
        .unwrap_or(false);
    if !already_there {
        window
            .navigate(parsed)
            .map_err(|err| format!("页面跳转失败：{err}"))?;
    }
    Ok(())
}

fn can_resume_main(url: &Url, port: u16, requested: Option<&str>) -> bool {
    requested.is_none()
        && is_allowed_relay_origin(url, port)
        && url.username().is_empty()
        && url.password().is_none()
        && url.path() == "/"
        && !url.query_pairs().any(|(key, _)| {
            matches!(key.as_ref(), "island" | "rail" | "pet" | "panel" | "compact")
        })
}

fn reveal_main_window(app: &AppHandle, window: &WebviewWindow) -> Result<(), String> {
    show_and_focus(window)?;
    notify_window_visibility(window, true);
    app.state::<DesktopState>().set_main_minimized(false);
    hide_island_if_unpinned(app);
    Ok(())
}

fn open_main_with_view(app: &AppHandle, port: u16, view: Option<&str>) -> Result<(), String> {
    let Some(window) = app.get_webview_window(MAIN_LABEL) else {
        return Err("主窗口尚未初始化".to_string());
    };

    // The workbench stores view, thread and tab state via history.replaceState.
    // Navigating to "/" on a plain restore would flash the initial artwork and
    // discard the live document. Keep the splash and explicit deep links intact.
    if window.url().is_ok_and(|url| can_resume_main(&url, port, view)) {
        return reveal_main_window(app, &window);
    }
    let clean_view = sanitize_view(view);
    let health = probe_relay(port);
    let target = relay_view_url(port, clean_view, false);

    if health.ok {
        let _ = navigate_if_changed(&window, &target);
    } else if let Some(view) = clean_view {
        // A second launch can arrive before or after the splash reads its IPC data.
        if let Ok(mut pending) = app.state::<DesktopState>().target_view.lock() {
            *pending = Some(view);
        }
        let _ = window.eval(&format!("window.__avalonSetTargetView?.({view:?});"));
    }

    reveal_main_window(app, &window)?;
    let _ = window.emit(
        "avalon://navigate",
        NavigateEvent {
            view: clean_view.map(str::to_string),
            url: target,
            reachable: health.ok,
        },
    );
    Ok(())
}

fn show_quick_panel_internal(app: &AppHandle, port: u16) -> Result<bool, String> {
    let Some(window) = app.get_webview_window(QUICK_PANEL_LABEL) else {
        return Err("快捷浮窗尚未初始化".to_string());
    };

    let health = probe_relay(port);
    if health.ok {
        let target = relay_view_url(port, Some("allowances"), true);
        let _ = navigate_if_changed(&window, &target);
    }

    position_quick_panel(&window);
    show_and_focus(&window)?;
    notify_window_visibility(&window, true);
    sync_tray_menu_states(app);
    Ok(true)
}

fn toggle_quick_panel_internal(app: &AppHandle, port: u16) -> Result<bool, String> {
    let Some(window) = app.get_webview_window(QUICK_PANEL_LABEL) else {
        return Err("快捷浮窗尚未初始化".to_string());
    };

    if window.is_visible().unwrap_or(false) {
        notify_window_visibility(&window, false);
        window
            .hide()
            .map_err(|err| format!("隐藏快捷浮窗失败：{err}"))?;
        sync_tray_menu_states(app);
        return Ok(false);
    }

    show_quick_panel_internal(app, port)
}

fn notify_island_dock_js(window: &WebviewWindow, dock: &str) {
    let clean = sanitize_island_dock(Some(dock));
    let script = format!(
        "window.__avalonSetIslandDock && window.__avalonSetIslandDock(\"{clean}\");"
    );
    let _ = window.eval(&script);
}

fn is_island_url_loaded(window: &WebviewWindow, port: u16) -> bool {
    let prefix = format!("{}/?island=1", relay_base_url(port));
    window
        .url()
        .ok()
        .map(|u| u.as_str().starts_with(&prefix))
        .unwrap_or(false)
}

fn is_pet_url_loaded(window: &WebviewWindow, port: u16) -> bool {
    let prefix = format!("{}/?pet=1", relay_base_url(port));
    window
        .url()
        .ok()
        .map(|u| u.as_str().starts_with(&prefix))
        .unwrap_or(false)
}

fn position_island_window_with_logical_size(
    window: &WebviewWindow,
    layout: &IslandLayout,
    logical_size_override: Option<(f64, f64)>,
    prefer_primary: bool,
) {
    if let Some((gx, gy, gw, gh, scale)) = resolve_window_work_area(window, prefer_primary) {
        let s = scale.max(0.5);
        let (win_w, win_h) = if let Some((lw, lh)) = logical_size_override {
            ((lw * s).round() as i32, (lh * s).round() as i32)
        } else {
            let win_size = window.outer_size().ok();
            let w = win_size
                .map(|sz| sz.width as i32)
                .unwrap_or((ISLAND_STAGE_W * s).round() as i32);
            let h = win_size
                .map(|sz| sz.height as i32)
                .unwrap_or((ISLAND_STAGE_H * s).round() as i32);
            (w, h)
        };
        let (x, y) = compute_island_target_pos(
            &layout.dock,
            layout.y_ratio,
            (gx, gy, gw, gh),
            win_w,
            win_h,
            s,
        );
        let _ = window.set_position(PhysicalPosition::new(x, y));
    }
}

fn position_island_window(app: &AppHandle, window: &WebviewWindow, prefer_primary: bool) {
    let state = app.state::<DesktopState>();
    let layout = state.island_layout();
    let _snap_guard = IslandSnapGuard::enter(&state);
    position_island_window_with_logical_size(window, &layout, None, prefer_primary);
}

fn snap_island_after_drag(app: &AppHandle, release: Option<PhysicalPosition<f64>>) {
    let state = app.state::<DesktopState>();
    if !state.is_island_dragging() {
        return;
    }
    let Some(window) = app.get_webview_window(ISLAND_LABEL) else {
        return;
    };
    let Ok(pos) = window.outer_position() else {
        return;
    };
    // A window straddling two monitors can still belong to the previous
    // monitor. Use the physical pointer at release, before the settle delay.
    let drop_area = release
        .and_then(|p| window.monitor_from_point(p.x, p.y).ok().flatten())
        .map(|m| {
            let area = m.work_area();
            (area.position.x, area.position.y, area.size.width as i32,
             area.size.height as i32, m.scale_factor())
        });
    let Some((gx, gy, gw, gh, scale)) = drop_area.or_else(|| resolve_window_work_area(&window, false)) else {
        return;
    };
    let s = scale.max(0.5);
    let win_size = window.outer_size().ok();
    let win_w = win_size
        .map(|sz| sz.width as i32)
        .unwrap_or((ISLAND_STAGE_W * s).round() as i32);
    let win_h = win_size
        .map(|sz| sz.height as i32)
        .unwrap_or((ISLAND_STAGE_H * s).round() as i32);

    let prev_layout = state.island_layout();
    let hit_rect = state.island_hit_rect();
    let (next_layout, target_x, target_y) = compute_island_snap_layout(
        pos.x,
        pos.y,
        win_w,
        win_h,
        hit_rect,
        (gx, gy, gw, gh),
        s,
        prev_layout.y_ratio,
    );

    state.set_island_layout(next_layout.clone());
    #[cfg(target_os = "windows")]
    state.set_island_last_logical_size(None);
    save_island_layout_to_disk(app, &next_layout);

    {
        let _snap_guard = IslandSnapGuard::enter(&state);
        // Move at the current size. Growing to the full 520px stage here
        // could move the window onto another monitor and undo a right drop.
        let _ = window.set_position(PhysicalPosition::new(target_x, target_y));
    }
    state.set_island_dragging(false);
    notify_island_dock_js(&window, &next_layout.dock);
    sync_tray_menu_states(app);
}

/// Ensures at most one debounced watcher thread tracks an active island drag session.
/// Prevents per-pixel thread spawning on WindowEvent::Moved and guarantees island_dragging
/// is cleared via IslandDragGuard even if the user releases without moving.
fn ensure_island_drag_watcher(app: AppHandle, start_seq: u64) {
    let drag_start_ms = {
        let state = app.state::<DesktopState>();
        if !state.try_claim_drag_watcher() {
            return;
        }
        state.touch_island_move_time()
    };
    let app_for_thread = app.clone();
    let spawn_res = std::thread::Builder::new()
        .name("avalon-island-drag-debounce".to_string())
        .spawn(move || {
            let st = app_for_thread.state::<DesktopState>();
            let _drag_guard = IslandDragGuard { state: &st };
            let mut release = None;

            loop {
                std::thread::sleep(Duration::from_millis(45));
                if st.is_quitting() || !st.is_island_dragging() {
                    break;
                }
                let now_ms = st.uptime_ms();
                let last_move_ms = st.island_last_move_ms();
                let idle_ms = now_ms.saturating_sub(last_move_ms);
                let elapsed_ms = now_ms.saturating_sub(drag_start_ms);
                let moved = st.island_move_seq() > start_seq;
                let mouse_down = is_primary_mouse_button_down();

                if elapsed_ms >= ISLAND_DRAG_MAX_MS {
                    if moved {
                        snap_island_after_drag(&app_for_thread, release);
                    }
                    break;
                }

                if mouse_down {
                    release = None;
                    continue;
                }

                #[cfg(target_os = "windows")]
                if moved && release.is_none() {
                    release = app_for_thread.cursor_position().ok();
                }
                if moved && idle_ms >= ISLAND_DRAG_SETTLE_MS {
                    snap_island_after_drag(&app_for_thread, release);
                    break;
                }

                if !moved && idle_ms >= ISLAND_DRAG_NO_MOVE_TIMEOUT_MS {
                    break;
                }
            }
        });

    if spawn_res.is_err() {
        let state = app.state::<DesktopState>();
        state.set_island_dragging(false);
        state.release_drag_watcher();
    }
}

fn apply_island_dock_internal(
    app: &AppHandle,
    mode: &str,
    show_if_hidden: bool,
) -> Result<String, String> {
    let clean = sanitize_island_dock(Some(mode)).to_string();
    let state = app.state::<DesktopState>();
    state.set_island_dragging(false);
    let mut layout = state.island_layout();
    layout.dock = clean.clone();
    state.set_island_layout(layout.clone());
    #[cfg(target_os = "windows")]
    state.set_island_last_logical_size(None);
    save_island_layout_to_disk(app, &layout);

    if let Some(window) = app.get_webview_window(ISLAND_LABEL) {
        if show_if_hidden && !window.is_visible().unwrap_or(false) {
            let port = state.port();
            let _ = show_island_window_internal(app, port, false);
            sync_tray_menu_states(app);
            return Ok(clean);
        }
        #[cfg(target_os = "windows")]
        {
            let _snap_guard = IslandSnapGuard::enter(&state);
            position_island_window_with_logical_size(&window, &layout, None, false);
        }
        #[cfg(not(target_os = "windows"))]
        {
            position_island_window(app, &window, false);
        }
        notify_island_dock_js(&window, &clean);
    }
    sync_tray_menu_states(app);
    Ok(clean)
}

fn reset_island_position_internal(app: &AppHandle) -> Result<String, String> {
    let state = app.state::<DesktopState>();
    state.set_island_dragging(false);
    let layout = IslandLayout::default();
    state.set_island_layout(layout.clone());
    #[cfg(target_os = "windows")]
    state.set_island_last_logical_size(None);
    save_island_layout_to_disk(app, &layout);

    if let Some(window) = app.get_webview_window(ISLAND_LABEL) {
        #[cfg(target_os = "windows")]
        {
            let _snap_guard = IslandSnapGuard::enter(&state);
            let _ = window.set_size(LogicalSize::new(ISLAND_STAGE_W, ISLAND_STAGE_H));
            position_island_window_with_logical_size(
                &window,
                &layout,
                Some((ISLAND_STAGE_W, ISLAND_STAGE_H)),
                true,
            );
        }
        #[cfg(not(target_os = "windows"))]
        {
            position_island_window(app, &window, true);
        }
        notify_island_dock_js(&window, &layout.dock);
    }
    sync_tray_menu_states(app);
    Ok(layout.dock)
}

fn reveal_island_window(
    app: &AppHandle,
    window: &WebviewWindow,
    layout: &IslandLayout,
) -> Result<(), String> {
    let state = app.state::<DesktopState>();
    state.set_island_show_requested(false);
    state.bump_island_show_generation();
    configure_transparent_overlay(window);
    let _ = window.set_ignore_cursor_events(false);
    state.set_island_cursor_ignored(false);
    if !state.is_island_dragging() && !window.is_visible().unwrap_or(false) {
        position_island_window(app, window, false);
    }
    window
        .show()
        .map_err(|err| format!("显示独立灵动岛失败：{err}"))?;
    notify_window_visibility(window, true);
    let prefs = state.desktop_prefs();
    notify_island_dock_js(window, &layout.dock);
    notify_desktop_prefs_js(window, &prefs);
    sync_tray_menu_states(app);
    Ok(())
}

fn spawn_island_ready_fallback(app: AppHandle, port: u16, generation: u64, user_explicit: bool) {
    let _ = std::thread::Builder::new()
        .name("avalon-island-ready-fallback".to_string())
        .spawn(move || {
            let deadline =
                Instant::now() + Duration::from_millis(ISLAND_READY_FALLBACK_TIMEOUT_MS);
            while Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(50));
                let state = app.state::<DesktopState>();
                if state.is_quitting()
                    || state.island_show_generation() != generation
                    || !state.is_island_show_requested()
                    || state.is_island_renderer_ready()
                {
                    return;
                }
            }

            let state = app.state::<DesktopState>();
            if state.island_show_generation() != generation {
                return;
            }
            let Some(window) = app.get_webview_window(ISLAND_LABEL) else {
                state.set_island_show_requested(false);
                return;
            };
            let page_loaded = is_island_url_loaded(&window, port);
            let should_reveal = should_reveal_island_on_fallback(
                state.is_island_show_requested(),
                user_explicit,
                page_loaded,
                state.is_island_renderer_ready(),
                state.is_quitting(),
            );
            if should_reveal {
                let layout = state.island_layout();
                let _ = reveal_island_window(&app, &window, &layout);
            } else {
                state.set_island_show_requested(false);
                sync_tray_menu_states(&app);
            }
        });
}

fn show_island_window_internal(app: &AppHandle, port: u16, auto: bool) -> Result<bool, String> {
    let Some(window) = app.get_webview_window(ISLAND_LABEL) else {
        return Err("桌面独立灵动岛尚未初始化".to_string());
    };

    let state = app.state::<DesktopState>();
    let layout = state.island_layout();
    let health = probe_relay(port);
    let already_loaded = is_island_url_loaded(&window, port);
    if !health.ok && !already_loaded {
        return Err("本机 Avalon 中继尚未就绪，暂无法显示独立灵动岛".to_string());
    }
    if !auto {
        state.set_island_pinned(true);
        if !state.desktop_prefs().island_enabled {
            let _ = update_desktop_prefs_internal(
                app,
                &DesktopPrefsPatch {
                    island_enabled: Some(true),
                    ..Default::default()
                },
            );
        }
    }

    configure_transparent_overlay(&window);

    // Fast path: island URL is already loaded and frontend completed the double-rAF handshake.
    if already_loaded && state.is_island_renderer_ready() {
        reveal_island_window(app, &window, &layout)?;
        return Ok(true);
    }

    // Zero-white-frame handshake path: arm show_requested BEFORE navigating so a fast
    // loopback load invoking island_renderer_ready can never lose the wakeup.
    position_island_window(app, &window, false);
    state.set_island_show_requested(true);
    let generation = state.bump_island_show_generation();

    if health.ok && !already_loaded {
        let target = relay_island_url_with_dock(port, &layout.dock);
        state.set_island_renderer_ready(false);
        if let Err(err) = navigate_if_changed(&window, &target) {
            state.set_island_show_requested(false);
            state.bump_island_show_generation();
            return Err(err);
        }
    }

    // SeqCst double-check after arming show_requested eliminates lost wakeups if
    // island_renderer_ready fired concurrently during in-flight load or navigation.
    if state.is_island_renderer_ready() {
        if state.is_island_show_requested() {
            reveal_island_window(app, &window, &layout)?;
        }
        return Ok(true);
    }

    spawn_island_ready_fallback(app.clone(), port, generation, !auto);
    sync_tray_menu_states(app);
    Ok(true)
}

fn hide_island_if_unpinned(app: &AppHandle) {
    let state = app.state::<DesktopState>();
    let Some(window) = app.get_webview_window(ISLAND_LABEL) else {
        return;
    };
    let visible = window.is_visible().unwrap_or(false) || state.is_island_show_requested();
    if should_auto_hide_island_on_restore(visible, state.is_island_pinned(), state.is_quitting()) {
        state.set_island_show_requested(false);
        state.set_island_cursor_ignored(false);
        state.bump_island_show_generation();
        let _ = window.set_ignore_cursor_events(false);
        notify_window_visibility(&window, false);
        let _ = window.hide();
        sync_tray_menu_states(app);
    }
}

fn maybe_auto_show_island_on_minimize(app: &AppHandle) {
    let state = app.state::<DesktopState>();
    let island_visible = app
        .get_webview_window(ISLAND_LABEL)
        .and_then(|win| win.is_visible().ok())
        .unwrap_or(false);
    if !should_auto_show_island_on_minimize(
        state.auto_island_on_minimize(),
        island_visible,
        state.is_quitting(),
    ) {
        return;
    }
    let handle = app.clone();
    let port = state.port();
    std::thread::spawn(move || {
        let _ = show_island_window_internal(&handle, port, true);
    });
}

fn toggle_island_window_internal(app: &AppHandle, port: u16) -> Result<bool, String> {
    let Some(window) = app.get_webview_window(ISLAND_LABEL) else {
        return Err("桌面独立灵动岛尚未初始化".to_string());
    };

    let state = app.state::<DesktopState>();
    if window.is_visible().unwrap_or(false) || state.is_island_show_requested() {
        state.set_island_pinned(false);
        state.set_island_show_requested(false);
        state.set_island_cursor_ignored(false);
        state.bump_island_show_generation();
        let _ = window.set_ignore_cursor_events(false);
        let _ = update_desktop_prefs_internal(
            app,
            &DesktopPrefsPatch {
                island_enabled: Some(false),
                ..Default::default()
            },
        );
        notify_window_visibility(&window, false);
        window
            .hide()
            .map_err(|err| format!("隐藏独立灵动岛失败：{err}"))?;
        sync_tray_menu_states(app);
        return Ok(false);
    }

    show_island_window_internal(app, port, false)
}

fn position_pet_window(window: &WebviewWindow) {
    if let Some((gx, gy, gw, gh, scale)) = resolve_window_work_area(window, true) {
        let s = scale.max(0.5);
        let win_size = window.outer_size().ok();
        let pet_w = win_size
            .map(|sz| sz.width as i32)
            .unwrap_or((PET_STAGE_W * s).round() as i32);
        let pet_h = win_size
            .map(|sz| sz.height as i32)
            .unwrap_or((PET_STAGE_H * s).round() as i32);
        let x = (gx + gw - pet_w - (24.0 * s).round() as i32).max(gx);
        let y = (gy + gh - pet_h - (28.0 * s).round() as i32).max(gy);
        let _ = window.set_position(PhysicalPosition::new(x, y));
    }
}

fn toggle_pet_window_internal(app: &AppHandle, port: u16) -> Result<bool, String> {
    let Some(window) = app.get_webview_window(PET_LABEL) else {
        return Err("Saber 桌面宠物窗口尚未初始化".to_string());
    };

    if window.is_visible().unwrap_or(false) {
        notify_window_visibility(&window, false);
        window
            .hide()
            .map_err(|err| format!("隐藏 Saber 桌面宠物失败：{err}"))?;
        sync_tray_menu_states(app);
        return Ok(false);
    }

    let health = probe_relay(port);
    let already_loaded = is_pet_url_loaded(&window, port);
    if !health.ok && !already_loaded {
        return Err("本机 Avalon 中继尚未就绪，暂无法显示 Saber 桌面宠物".to_string());
    }
    configure_transparent_overlay(&window);
    if health.ok && !already_loaded {
        let target = relay_pet_url(port);
        let _ = navigate_if_changed(&window, &target);
        configure_transparent_overlay(&window);
    }
    position_pet_window(&window);
    window
        .show()
        .map_err(|err| format!("显示 Saber 桌面宠物失败：{err}"))?;
    notify_window_visibility(&window, true);
    sync_tray_menu_states(app);
    Ok(true)
}

#[tauri::command]
async fn check_relay_health(
    port: Option<u16>,
    state: State<'_, DesktopState>,
) -> Result<RelayHealth, String> {
    let resolved = normalize_port(port, state.port())?;
    tauri::async_runtime::spawn_blocking(move || probe_relay(resolved))
        .await
        .map_err(|err| format!("中继探测任务异常：{err}"))
}

#[tauri::command]
fn get_desktop_info(state: State<'_, DesktopState>) -> DesktopInfo {
    let mut info = build_desktop_info(state.port(), state.auto_island_on_minimize());
    if let Ok(pending) = state.target_view.lock() {
        info.target_view = (*pending).map(str::to_owned);
    }
    info
}

#[tauri::command]
fn set_relay_port(port: u16, state: State<'_, DesktopState>) -> Result<DesktopInfo, String> {
    let valid = normalize_port(Some(port), state.port())?;
    state.set_port(valid);
    Ok(build_desktop_info(valid, state.auto_island_on_minimize()))
}

#[tauri::command]
async fn start_local_relay(
    app: AppHandle,
    state: State<'_, DesktopState>,
) -> Result<StartRelayResult, String> {
    let port = state.port();
    let resource_dir = app.path().resource_dir().ok();
    tauri::async_runtime::spawn_blocking(move || {
        start_local_relay_service_with_resource(port, resource_dir.as_deref())
    })
    .await
    .map_err(|err| format!("启动任务异常：{err}"))?
}

#[tauri::command]
async fn open_quick_panel(
    app: AppHandle,
    state: State<'_, DesktopState>,
) -> Result<bool, String> {
    let port = state.port();
    tauri::async_runtime::spawn_blocking(move || show_quick_panel_internal(&app, port))
        .await
        .map_err(|err| format!("打开快捷浮窗失败：{err}"))?
}

#[tauri::command]
async fn toggle_quick_panel(
    app: AppHandle,
    state: State<'_, DesktopState>,
) -> Result<bool, String> {
    let port = state.port();
    tauri::async_runtime::spawn_blocking(move || toggle_quick_panel_internal(&app, port))
        .await
        .map_err(|err| format!("切换快捷浮窗失败：{err}"))?
}

#[tauri::command]
async fn toggle_dynamic_island(
    app: AppHandle,
    state: State<'_, DesktopState>,
) -> Result<bool, String> {
    let port = state.port();
    tauri::async_runtime::spawn_blocking(move || toggle_island_window_internal(&app, port))
        .await
        .map_err(|err| format!("切换桌面独立灵动岛失败：{err}"))?
}

#[tauri::command]
async fn toggle_saber_pet(
    app: AppHandle,
    state: State<'_, DesktopState>,
) -> Result<bool, String> {
    let port = state.port();
    tauri::async_runtime::spawn_blocking(move || toggle_pet_window_internal(&app, port))
        .await
        .map_err(|err| format!("切换 Saber 桌面宠物失败：{err}"))?
}

#[tauri::command]
fn pet_start_drag(app: AppHandle) -> Result<(), String> {
    let Some(window) = app.get_webview_window(PET_LABEL) else {
        return Err("Saber 桌面宠物窗口尚未初始化".to_string());
    };
    window
        .start_dragging()
        .map_err(|err| format!("拖动 Saber 桌面宠物失败：{err}"))
}

#[tauri::command]
fn set_pet_hit_rect(
    app: AppHandle,
    x: f64,
    y: f64,
    w: Option<f64>,
    h: Option<f64>,
    width: Option<f64>,
    height: Option<f64>,
) -> Result<(), String> {
    let clean_rect = compute_pet_hit_rect(x, y, w.or(width), h.or(height));
    let state = app.state::<DesktopState>();
    state.set_pet_hit_rect(clean_rect);

    if let Some(window) = app.get_webview_window(PET_LABEL) {
        if window.is_visible().unwrap_or(false) {
            let _ = window.set_ignore_cursor_events(false);
        }
    }
    Ok(())
}

#[tauri::command]
fn set_auto_island_on_minimize(
    app: AppHandle,
    enabled: bool,
    state: State<'_, DesktopState>,
) -> bool {
    state.set_auto_island_on_minimize(enabled);
    let _ = update_desktop_prefs_internal(
        &app,
        &DesktopPrefsPatch {
            auto_launch_island_on_minimize: Some(enabled),
            ..Default::default()
        },
    );
    sync_tray_menu_states(&app);
    enabled
}

#[tauri::command]
async fn focus_main_window(
    app: AppHandle,
    view: Option<String>,
    state: State<'_, DesktopState>,
) -> Result<(), String> {
    let port = state.port();
    tauri::async_runtime::spawn_blocking(move || {
        open_main_with_view(&app, port, view.as_deref())
    })
    .await
    .map_err(|err| format!("聚焦主窗口失败：{err}"))?
}

#[tauri::command]
fn send_native_notification(app: AppHandle, title: String, body: String) -> Result<(), String> {
    send_os_notification(&app, &title, &body)
}

#[tauri::command]
fn window_minimize(app: AppHandle) -> Result<(), String> {
    let Some(window) = app.get_webview_window(MAIN_LABEL) else {
        return Err("主窗口尚未初始化".to_string());
    };
    notify_window_visibility(&window, false);
    window
        .minimize()
        .map_err(|err| format!("最小化失败：{err}"))?;
    app.state::<DesktopState>().set_main_minimized(true);
    maybe_auto_show_island_on_minimize(&app);
    Ok(())
}

#[tauri::command]
fn window_toggle_maximize(app: AppHandle) -> Result<(), String> {
    let Some(window) = app.get_webview_window(MAIN_LABEL) else {
        return Err("主窗口尚未初始化".to_string());
    };
    if window.is_maximized().unwrap_or(false) {
        window.unmaximize().map_err(|err| format!("还原窗口失败：{err}"))
    } else {
        window.maximize().map_err(|err| format!("最大化失败：{err}"))
    }
}

#[tauri::command]
fn window_close(app: AppHandle) -> Result<(), String> {
    let state = app.state::<DesktopState>();
    if state.close_to_tray() && !state.is_quitting() {
        if let Some(window) = app.get_webview_window(MAIN_LABEL) {
            notify_window_visibility(&window, false);
            let _ = window.hide();
        }
        state.set_main_minimized(true);
        maybe_auto_show_island_on_minimize(&app);
        sync_tray_menu_states(&app);
        return Ok(());
    }
    shutdown_app(&app);
    Ok(())
}

#[tauri::command]
fn window_start_drag(app: AppHandle) -> Result<(), String> {
    let Some(window) = app.get_webview_window(MAIN_LABEL) else {
        return Err("主窗口尚未初始化".to_string());
    };
    window.start_dragging().map_err(|err| format!("拖动窗口失败：{err}"))
}

#[tauri::command]
fn island_start_drag(app: AppHandle) -> Result<(), String> {
    let Some(window) = app.get_webview_window(ISLAND_LABEL) else {
        return Err("桌面独立灵动岛尚未初始化".to_string());
    };
    let state = app.state::<DesktopState>();
    let _ = window.set_ignore_cursor_events(false);
    state.set_island_cursor_ignored(false);
    let start_seq = state.island_move_seq();
    state.set_island_dragging(true);
    state.touch_island_move_time();
    ensure_island_drag_watcher(app.clone(), start_seq);
    let res = window
        .start_dragging()
        .map_err(|err| format!("拖动桌面独立灵动岛失败：{err}"));
    if res.is_err() {
        state.set_island_dragging(false);
    }
    res
}

#[tauri::command]
fn island_set_dock(
    app: AppHandle,
    mode: Option<String>,
    dock: Option<String>,
) -> Result<String, String> {
    let target = mode.or(dock).unwrap_or_else(|| "top".to_string());
    apply_island_dock_internal(&app, &target, false)
}

#[tauri::command]
fn island_get_dock(state: State<'_, DesktopState>) -> String {
    state.island_dock()
}

#[tauri::command]
fn island_reset_position(app: AppHandle) -> Result<String, String> {
    reset_island_position_internal(&app)
}

#[tauri::command]
fn set_island_hit_rect(
    app: AppHandle,
    x: f64,
    y: f64,
    w: Option<f64>,
    h: Option<f64>,
    width: Option<f64>,
    height: Option<f64>,
    expanded: Option<bool>,
) -> Result<(), String> {
    let resolved_w = w.or(width).unwrap_or(300.0);
    let resolved_h = h.or(height).unwrap_or(52.0);
    let clean_rect = IslandHitRect {
        x: if x.is_finite() {
            x.clamp(0.0, ISLAND_STAGE_W - 48.0)
        } else {
            0.0
        },
        y: if y.is_finite() {
            y.clamp(0.0, ISLAND_STAGE_H - 28.0)
        } else {
            0.0
        },
        w: if resolved_w.is_finite() {
            resolved_w.clamp(48.0, ISLAND_STAGE_W)
        } else {
            300.0
        },
        h: if resolved_h.is_finite() {
            resolved_h.clamp(28.0, ISLAND_STAGE_H)
        } else {
            52.0
        },
    };
    let state = app.state::<DesktopState>();
    state.set_island_hit_rect(clean_rect);

    #[cfg(target_os = "windows")]
    {
        if !state.is_island_dragging() {
            if let Some(window) = app.get_webview_window(ISLAND_LABEL) {
                if window.is_visible().unwrap_or(false) {
                    let layout = state.island_layout();
                    let (target_w, target_h) = compute_windows_island_logical_size(
                        &layout.dock,
                        clean_rect.w,
                        clean_rect.h,
                        expanded,
                    );
                    let needs_resize = state
                        .island_last_logical_size()
                        .map(|(lw, lh)| {
                            (lw - target_w).abs() >= 2.0 || (lh - target_h).abs() >= 2.0
                        })
                        .unwrap_or(true);
                    if needs_resize {
                        let _snap_guard = IslandSnapGuard::enter(&state);
                        let _ = window.set_size(LogicalSize::new(target_w, target_h));
                        state.set_island_last_logical_size(Some((target_w, target_h)));
                        position_island_window_with_logical_size(
                            &window,
                            &layout,
                            Some((target_w, target_h)),
                            false,
                        );
                    }
                }
            }
        }
    }
    #[cfg(not(target_os = "windows"))]
    let _ = expanded;

    Ok(())
}

fn build_island_popup_menu(
    app: &AppHandle,
    current_dock: &str,
    island_visible: bool,
    island_quiet_mode: bool,
) -> tauri::Result<Menu<tauri::Wry>> {
    let open_main = MenuItemBuilder::with_id("island_open_main", "打开 Avalon 主窗口").build(app)?;
    let view_allowances =
        MenuItemBuilder::with_id("island_view_allowances", "订阅额度总览").build(app)?;
    let view_roundtable =
        MenuItemBuilder::with_id("island_view_roundtable", "圆桌与交接").build(app)?;
    let view_grants = MenuItemBuilder::with_id("island_view_grants", "成员授权").build(app)?;
    let dock_top = CheckMenuItemBuilder::with_id("island_dock_top", "顶部停靠")
        .checked(current_dock == "top")
        .build(app)?;
    let dock_left = CheckMenuItemBuilder::with_id("island_dock_left", "左侧停靠")
        .checked(current_dock == "left")
        .build(app)?;
    let dock_right = CheckMenuItemBuilder::with_id("island_dock_right", "右侧停靠")
        .checked(current_dock == "right")
        .build(app)?;
    let reset_pos =
        MenuItemBuilder::with_id("island_reset_pos", "重置回顶部居中").build(app)?;
    let quiet_mode = CheckMenuItemBuilder::with_id("island_quiet_mode", "静默灵动岛")
        .checked(island_quiet_mode)
        .build(app)?;
    let toggle_label = if island_visible {
        "隐藏悬浮灵动岛"
    } else {
        "显示悬浮灵动岛"
    };
    let toggle_island =
        MenuItemBuilder::with_id("island_toggle_island", toggle_label).build(app)?;
    let toggle_pet =
        MenuItemBuilder::with_id("island_toggle_pet", "切换 Saber 桌面宠物").build(app)?;
    let quit = MenuItemBuilder::with_id("island_quit", "完全退出 Avalon").build(app)?;

    MenuBuilder::new(app)
        .item(&open_main)
        .item(&view_allowances)
        .item(&view_roundtable)
        .item(&view_grants)
        .separator()
        .item(&dock_top)
        .item(&dock_left)
        .item(&dock_right)
        .item(&reset_pos)
        .separator()
        .item(&quiet_mode)
        .item(&toggle_island)
        .item(&toggle_pet)
        .separator()
        .item(&quit)
        .build()
}

fn handle_island_popup_menu_event(app: &AppHandle, id: &str) {
    let port = app.state::<DesktopState>().port();
    match id {
        "island_open_main" => {
            let handle = app.clone();
            std::thread::spawn(move || {
                let _ = open_main_with_view(&handle, port, None);
            });
        }
        "island_view_allowances" => {
            let handle = app.clone();
            std::thread::spawn(move || {
                let _ = open_main_with_view(&handle, port, Some("allowances"));
            });
        }
        "island_view_roundtable" => {
            let handle = app.clone();
            std::thread::spawn(move || {
                let _ = open_main_with_view(&handle, port, Some("roundtable"));
            });
        }
        "island_view_grants" => {
            let handle = app.clone();
            std::thread::spawn(move || {
                let _ = open_main_with_view(&handle, port, Some("grants"));
            });
        }
        "island_dock_top" => {
            let _ = apply_island_dock_internal(app, "top", false);
        }
        "island_dock_left" => {
            let _ = apply_island_dock_internal(app, "left", false);
        }
        "island_dock_right" => {
            let _ = apply_island_dock_internal(app, "right", false);
        }
        "island_reset_pos" => {
            let _ = reset_island_position_internal(app);
        }
        "island_quiet_mode" => {
            let current = app.state::<DesktopState>().desktop_prefs().island_quiet_mode;
            let _ = update_desktop_prefs_internal(
                app,
                &DesktopPrefsPatch {
                    island_quiet_mode: Some(!current),
                    ..Default::default()
                },
            );
        }
        "island_toggle_island" => {
            let handle = app.clone();
            std::thread::spawn(move || {
                let _ = toggle_island_window_internal(&handle, port);
            });
        }
        "island_toggle_pet" => {
            let handle = app.clone();
            std::thread::spawn(move || {
                let _ = toggle_pet_window_internal(&handle, port);
            });
        }
        "island_quit" => {
            shutdown_app(app);
        }
        _ => {}
    }
}

#[tauri::command]
fn show_island_menu(
    app: AppHandle,
    x: Option<f64>,
    y: Option<f64>,
) -> Result<(), String> {
    let _ = (x, y);
    let Some(window) = app.get_webview_window(ISLAND_LABEL) else {
        return Err("桌面独立灵动岛尚未初始化".to_string());
    };
    let state = app.state::<DesktopState>();
    let current_dock = state.island_dock();
    let island_quiet_mode = state.desktop_prefs().island_quiet_mode;
    let island_visible = window.is_visible().unwrap_or(false);
    let menu = build_island_popup_menu(&app, &current_dock, island_visible, island_quiet_mode)
        .map_err(|err| format!("构建灵动岛菜单失败：{err}"))?;
    window
        .popup_menu(&menu)
        .map_err(|err| format!("弹出灵动岛菜单失败：{err}"))
}

#[tauri::command]
fn island_renderer_ready(
    app: AppHandle,
    state: State<'_, DesktopState>,
) -> Result<bool, String> {
    state.set_island_renderer_ready(true);
    let prefs = state.desktop_prefs();
    let show_requested = state.is_island_show_requested();
    if !should_reveal_island_on_ready(show_requested, prefs.island_enabled, state.is_quitting()) {
        if let Some(window) = app.get_webview_window(ISLAND_LABEL) {
            notify_desktop_prefs_js(&window, &prefs);
        }
        return Ok(false);
    }
    if prefs.island_enabled {
        state.set_island_pinned(true);
    }
    let Some(window) = app.get_webview_window(ISLAND_LABEL) else {
        return Err("桌面独立灵动岛尚未初始化".to_string());
    };
    let layout = state.island_layout();
    reveal_island_window(&app, &window, &layout)?;
    Ok(true)
}

#[tauri::command]
fn get_desktop_prefs(state: State<'_, DesktopState>) -> DesktopPrefs {
    state.desktop_prefs()
}

#[tauri::command]
fn set_desktop_prefs(
    app: AppHandle,
    prefs: Option<DesktopPrefsPatch>,
    island_enabled: Option<bool>,
    island_quiet_mode: Option<bool>,
    close_to_tray: Option<bool>,
    auto_launch_island_on_minimize: Option<bool>,
    auto_start_model_gateway: Option<bool>,
    model_gateway_port: Option<u16>,
    color_scheme: Option<String>,
    state: State<'_, DesktopState>,
) -> Result<DesktopPrefs, String> {
    let mut merged = prefs.unwrap_or_default();
    if island_enabled.is_some() {
        merged.island_enabled = island_enabled;
    }
    if island_quiet_mode.is_some() {
        merged.island_quiet_mode = island_quiet_mode;
    }
    if close_to_tray.is_some() {
        merged.close_to_tray = close_to_tray;
    }
    if auto_launch_island_on_minimize.is_some() {
        merged.auto_launch_island_on_minimize = auto_launch_island_on_minimize;
    }
    if auto_start_model_gateway.is_some() {
        merged.auto_start_model_gateway = auto_start_model_gateway;
    }
    if model_gateway_port.is_some() {
        merged.model_gateway_port = model_gateway_port;
    }
    if color_scheme.is_some() {
        merged.color_scheme = color_scheme;
    }

    let updated = update_desktop_prefs_internal(&app, &merged)?;

    #[cfg(target_os = "windows")]
    if merged.auto_start_model_gateway.is_some() || merged.model_gateway_port.is_some() {
        let port = state.port();
        let resource_dir = app.path().resource_dir().ok();
        std::thread::spawn(move || {
            let _ = ensure_windows_autostart_with_resource(port, resource_dir.as_deref());
        });
    }

    #[cfg(target_os = "macos")]
    if merged.auto_start_model_gateway.is_some() || merged.model_gateway_port.is_some() {
        let port = state.port();
        let resource_dir = app.path().resource_dir().ok();
        std::thread::spawn(move || {
            let _ = ensure_macos_autostart_with_resource(port, resource_dir.as_deref());
        });
    }

    if let Some(ref scheme) = updated.color_scheme {
        if merged.color_scheme.is_some() {
            apply_color_scheme_to_windows(&app, scheme);
        }
    }

    if let Some(enabled) = merged.island_enabled {
        if !enabled {
            state.set_island_pinned(false);
            state.set_island_show_requested(false);
            state.set_island_cursor_ignored(false);
            state.bump_island_show_generation();
            if let Some(window) = app.get_webview_window(ISLAND_LABEL) {
                let _ = window.set_ignore_cursor_events(false);
                notify_window_visibility(&window, false);
                let _ = window.hide();
            }
            sync_tray_menu_states(&app);
        } else {
            let handle = app.clone();
            let port = state.port();
            std::thread::spawn(move || {
                let _ = show_island_window_internal(&handle, port, false);
            });
        }
    }

    Ok(updated)
}

#[tauri::command]
fn set_island_ignore_cursor(
    app: AppHandle,
    ignore: bool,
    state: State<'_, DesktopState>,
) -> Result<bool, String> {
    let Some(window) = app.get_webview_window(ISLAND_LABEL) else {
        return Err("桌面独立灵动岛尚未初始化".to_string());
    };
    let mut effective_ignore = if state.is_island_dragging() {
        false
    } else {
        ignore
    };
    if effective_ignore {
        if !window.is_visible().unwrap_or(false) {
            effective_ignore = false;
        } else if let (Ok(cursor), Ok(pos), Ok(size)) = (
            window.cursor_position(),
            window.outer_position(),
            window.outer_size(),
        ) {
            let scale = window.scale_factor().unwrap_or(1.0);
            let hit_rect = state.island_hit_rect();
            if is_cursor_inside_island_hit_zone(
                cursor.x,
                cursor.y,
                pos.x,
                pos.y,
                size.width,
                size.height,
                hit_rect,
                scale,
                cfg!(target_os = "windows"),
            ) {
                effective_ignore = false;
            }
        }
    }
    window
        .set_ignore_cursor_events(effective_ignore)
        .map_err(|err| format!("设置灵动岛鼠标穿透失败：{err}"))?;
    state.set_island_cursor_ignored(effective_ignore);
    if effective_ignore {
        ensure_island_cursor_watcher(app);
    }
    Ok(effective_ignore)
}

#[tauri::command]
fn set_color_scheme(app: AppHandle, scheme: String) -> Result<(), String> {
    let clean = normalize_color_scheme(Some(scheme.as_str()))
        .unwrap_or_else(|| "dark".to_string());
    apply_color_scheme_to_windows(&app, &clean);
    let _ = update_desktop_prefs_internal(
        &app,
        &DesktopPrefsPatch {
            color_scheme: Some(clean),
            ..Default::default()
        },
    );
    Ok(())
}

#[tauri::command]
fn quit_app(app: AppHandle) {
    shutdown_app(&app);
}

#[tauri::command]
fn open_external_url(url: String) -> Result<(), String> {
    let validated = validate_external_https_url(&url)?;
    launch_validated_external_url(&validated)
}

#[cfg(target_os = "macos")]
fn build_macos_app_menu(app: &tauri::App) -> tauri::Result<Menu<tauri::Wry>> {
    let about = PredefinedMenuItem::about(
        app,
        Some("关于 Avalon"),
        Some(AboutMetadata {
            name: Some("Avalon".to_string()),
            version: Some(relay::APP_VERSION.to_string()),
            ..Default::default()
        }),
    )?;
    let hide = PredefinedMenuItem::hide(app, Some("隐藏 Avalon"))?;
    let hide_others = PredefinedMenuItem::hide_others(app, Some("隐藏其他"))?;
    let show_all = PredefinedMenuItem::show_all(app, Some("全部显示"))?;
    let app_quit = MenuItemBuilder::with_id("app_quit", "退出 Avalon")
        .accelerator("Cmd+Q")
        .build(app)?;

    let app_submenu = SubmenuBuilder::new(app, "Avalon")
        .item(&about)
        .separator()
        .item(&hide)
        .item(&hide_others)
        .item(&show_all)
        .separator()
        .item(&app_quit)
        .build()?;

    let undo = PredefinedMenuItem::undo(app, None)?;
    let redo = PredefinedMenuItem::redo(app, None)?;
    let cut = PredefinedMenuItem::cut(app, None)?;
    let copy = PredefinedMenuItem::copy(app, None)?;
    let paste = PredefinedMenuItem::paste(app, None)?;
    let select_all = PredefinedMenuItem::select_all(app, None)?;

    let edit_submenu = SubmenuBuilder::new(app, "编辑")
        .item(&undo)
        .item(&redo)
        .separator()
        .item(&cut)
        .item(&copy)
        .item(&paste)
        .item(&select_all)
        .build()?;

    let app_open_main = MenuItemBuilder::with_id("app_open_main", "打开 Avalon 主窗口")
        .accelerator("Cmd+1")
        .build(app)?;
    let app_toggle_island = MenuItemBuilder::with_id("app_toggle_island", "切换悬浮灵动岛")
        .accelerator("Cmd+Shift+I")
        .build(app)?;
    let app_toggle_pet = MenuItemBuilder::with_id("app_toggle_pet", "切换 Saber 桌面宠物")
        .accelerator("Cmd+Shift+P")
        .build(app)?;
    let minimize = PredefinedMenuItem::minimize(app, Some("最小化"))?;
    let close_window = PredefinedMenuItem::close_window(app, Some("关闭窗口"))?;

    let window_submenu = SubmenuBuilder::new(app, "窗口")
        .item(&app_open_main)
        .item(&app_toggle_island)
        .item(&app_toggle_pet)
        .separator()
        .item(&minimize)
        .item(&close_window)
        .build()?;

    MenuBuilder::new(app)
        .item(&app_submenu)
        .item(&edit_submenu)
        .item(&window_submenu)
        .build()
}

fn handle_app_menu_event(app: &AppHandle, id: &str) {
    let port = app.state::<DesktopState>().port();
    match id {
        "app_open_main" => {
            let handle = app.clone();
            std::thread::spawn(move || {
                let _ = open_main_with_view(&handle, port, None);
            });
        }
        "app_toggle_island" => {
            let handle = app.clone();
            std::thread::spawn(move || {
                let _ = toggle_island_window_internal(&handle, port);
                sync_tray_menu_states(&handle);
            });
        }
        "app_toggle_pet" => {
            let handle = app.clone();
            std::thread::spawn(move || {
                let _ = toggle_pet_window_internal(&handle, port);
                sync_tray_menu_states(&handle);
            });
        }
        "app_quit" => {
            shutdown_app(app);
        }
        _ => handle_island_popup_menu_event(app, id),
    }
}

#[cfg(target_os = "macos")]
fn load_macos_tray_template_icon(app: &tauri::App) -> Option<Image<'static>> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(res_dir) = app.path().resource_dir() {
        candidates.push(res_dir.join("icons").join("tray-template.png"));
        candidates.push(res_dir.join("tray-template.png"));
    }
    #[cfg(debug_assertions)]
    {
        candidates.push(
            PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("icons")
                .join("tray-template.png"),
        );
    }
    for path in candidates {
        if path.is_file() && !is_symlink_path(&path) {
            if let Ok(img) = Image::from_path(&path) {
                return Some(img);
            }
        }
    }
    None
}

#[cfg(not(target_os = "macos"))]
fn load_macos_tray_template_icon(_app: &tauri::App) -> Option<Image<'static>> {
    None
}

fn build_tray(app: &tauri::App) -> tauri::Result<()> {
    let state = app.state::<DesktopState>();
    let initial_dock = state.island_dock();
    let initial_prefs = state.desktop_prefs();
    let open_main = MenuItemBuilder::with_id("open_main", "打开 Avalon 星海工作台").build(app)?;
    let toggle_quick = CheckMenuItemBuilder::with_id("toggle_quick", "快捷状态浮窗")
        .checked(false)
        .build(app)?;
    let toggle_island = CheckMenuItemBuilder::with_id("toggle_island", "切换桌面独立灵动岛")
        .checked(false)
        .build(app)?;
    let tray_island_quiet_mode =
        CheckMenuItemBuilder::with_id("tray_island_quiet_mode", "静默灵动岛")
            .checked(initial_prefs.island_quiet_mode)
            .build(app)?;
    let tray_dock_top = CheckMenuItemBuilder::with_id("tray_dock_top", "顶部停靠")
        .checked(initial_dock == "top")
        .build(app)?;
    let tray_dock_left = CheckMenuItemBuilder::with_id("tray_dock_left", "左侧停靠")
        .checked(initial_dock == "left")
        .build(app)?;
    let tray_dock_right = CheckMenuItemBuilder::with_id("tray_dock_right", "右侧停靠")
        .checked(initial_dock == "right")
        .build(app)?;
    let tray_reset_island =
        MenuItemBuilder::with_id("tray_reset_island", "重置回顶部居中").build(app)?;
    let toggle_pet = CheckMenuItemBuilder::with_id("toggle_pet", "召唤 / 收起 Saber 桌面宠物")
        .checked(false)
        .build(app)?;
    let auto_minimize_island =
        CheckMenuItemBuilder::with_id("auto_minimize_island", "最小化时自动浮出桌面灵动岛")
            .checked(initial_prefs.auto_launch_island_on_minimize)
            .build(app)?;
    let tray_close_to_tray =
        CheckMenuItemBuilder::with_id("tray_close_to_tray", "关闭时最小化到托盘")
            .checked(initial_prefs.close_to_tray)
            .build(app)?;
    let view_roundtable = MenuItemBuilder::with_id("view_roundtable", "圆桌与交接").build(app)?;
    let view_grants = MenuItemBuilder::with_id("view_grants", "成员授权").build(app)?;
    let view_connections = MenuItemBuilder::with_id("view_connections", "互联状态").build(app)?;
    let view_library = MenuItemBuilder::with_id("view_library", "资源库").build(app)?;
    let view_artifacts = MenuItemBuilder::with_id("view_artifacts", "交付成果").build(app)?;
    let view_extensions = MenuItemBuilder::with_id("view_extensions", "扩展与插件").build(app)?;
    let view_allowances = MenuItemBuilder::with_id("view_allowances", "订阅额度").build(app)?;
    let view_gateway = MenuItemBuilder::with_id("view_gateway", "模型网关").build(app)?;
    let view_agents = MenuItemBuilder::with_id("view_agents", "Agent 生态").build(app)?;
    let check_health = MenuItemBuilder::with_id("check_health", "检查本机中继服务").build(app)?;
    let quit = MenuItemBuilder::with_id("quit", "退出 Avalon").build(app)?;

    app.state::<DesktopState>().set_tray_handles(TrayMenuHandles {
        toggle_quick: toggle_quick.clone(),
        toggle_island: toggle_island.clone(),
        island_quiet_mode: tray_island_quiet_mode.clone(),
        toggle_pet: toggle_pet.clone(),
        dock_top: tray_dock_top.clone(),
        dock_left: tray_dock_left.clone(),
        dock_right: tray_dock_right.clone(),
        auto_minimize_island: auto_minimize_island.clone(),
        close_to_tray: tray_close_to_tray.clone(),
    });

    let companion_submenu = SubmenuBuilder::new(app, "桌面伴侣与窗口设置")
        .item(&tray_island_quiet_mode)
        .item(&auto_minimize_island)
        .item(&tray_close_to_tray)
        .separator()
        .item(&tray_dock_top)
        .item(&tray_dock_left)
        .item(&tray_dock_right)
        .item(&tray_reset_island)
        .build()?;

    let views_submenu = SubmenuBuilder::new(app, "快速前往视图")
        .item(&view_roundtable)
        .item(&view_grants)
        .item(&view_connections)
        .item(&view_library)
        .item(&view_artifacts)
        .item(&view_allowances)
        .item(&view_gateway)
        .item(&view_extensions)
        .item(&view_agents)
        .build()?;

    let menu = MenuBuilder::new(app)
        .item(&open_main)
        .item(&toggle_quick)
        .separator()
        .item(&toggle_island)
        .item(&toggle_pet)
        .item(&companion_submenu)
        .item(&views_submenu)
        .separator()
        .item(&check_health)
        .separator()
        .item(&quit)
        .build()?;

    let mut tray_builder = TrayIconBuilder::with_id("avalon-tray")
        .tooltip("Avalon · Together, Further.")
        .menu(&menu)
        .show_menu_on_left_click(cfg!(target_os = "macos"))
        .on_menu_event(|app, event| {
            let port = app.state::<DesktopState>().port();
            match event.id().as_ref() {
                "open_main" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = open_main_with_view(&handle, port, None);
                    });
                }
                "toggle_quick" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = toggle_quick_panel_internal(&handle, port);
                        sync_tray_menu_states(&handle);
                    });
                }
                "toggle_island" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = toggle_island_window_internal(&handle, port);
                        sync_tray_menu_states(&handle);
                    });
                }
                "tray_dock_top" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = apply_island_dock_internal(&handle, "top", true);
                    });
                }
                "tray_dock_left" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = apply_island_dock_internal(&handle, "left", true);
                    });
                }
                "tray_dock_right" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = apply_island_dock_internal(&handle, "right", true);
                    });
                }
                "tray_reset_island" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = reset_island_position_internal(&handle);
                    });
                }
                "toggle_pet" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = toggle_pet_window_internal(&handle, port);
                        sync_tray_menu_states(&handle);
                    });
                }
                "tray_island_quiet_mode" => {
                    let next = !app.state::<DesktopState>().desktop_prefs().island_quiet_mode;
                    if update_desktop_prefs_internal(
                        app,
                        &DesktopPrefsPatch {
                            island_quiet_mode: Some(next),
                            ..Default::default()
                        },
                    )
                    .is_err()
                    {
                        sync_tray_menu_states(app);
                    }
                }
                "auto_minimize_island" => {
                    let state = app.state::<DesktopState>();
                    let next = !state.auto_island_on_minimize();
                    state.set_auto_island_on_minimize(next);
                    let _ = update_desktop_prefs_internal(
                        app,
                        &DesktopPrefsPatch {
                            auto_launch_island_on_minimize: Some(next),
                            ..Default::default()
                        },
                    );
                    sync_tray_menu_states(app);
                }
                "tray_close_to_tray" => {
                    let next = !app.state::<DesktopState>().close_to_tray();
                    if update_desktop_prefs_internal(
                        app,
                        &DesktopPrefsPatch {
                            close_to_tray: Some(next),
                            ..Default::default()
                        },
                    )
                    .is_err()
                    {
                        sync_tray_menu_states(app);
                    }
                }
                "view_roundtable" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = open_main_with_view(&handle, port, Some("roundtable"));
                    });
                }
                "view_allowances" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = open_main_with_view(&handle, port, Some("allowances"));
                    });
                }
                id @ ("view_library" | "view_artifacts" | "view_extensions" | "view_grants" | "view_connections") => {
                    let view = id.trim_start_matches("view_").to_owned();
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = open_main_with_view(&handle, port, Some(&view));
                    });
                }
                "view_gateway" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = open_main_with_view(&handle, port, Some("gateway"));
                    });
                }
                "view_agents" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let _ = open_main_with_view(&handle, port, Some("agents"));
                    });
                }
                "check_health" => {
                    let handle = app.clone();
                    std::thread::spawn(move || {
                        let health = probe_relay(port);
                        let _ = handle.emit("avalon://relay-health", &health);
                        let _ = send_os_notification(&handle, "Avalon 本机中继状态", &health.message);
                    });
                }
                "quit" => {
                    shutdown_app(app);
                }
                _ => {}
            }
        })
        .on_tray_icon_event(|tray, event| {
            if cfg!(not(target_os = "macos")) {
                let app = tray.app_handle().clone();
                let port = app.state::<DesktopState>().port();
                if let TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                } = event
                {
                    if app.state::<DesktopState>().claim_tray_click() {
                        std::thread::spawn(move || {
                            let _ = open_main_with_view(&app, port, None);
                        });
                    }
                }
            }
        });

    if let Some(icon) = load_macos_tray_template_icon(app) {
        #[allow(deprecated)]
        {
            tray_builder = tray_builder.icon(icon).icon_as_template(true);
        }
    } else if let Some(icon) = app.default_window_icon() {
        tray_builder = tray_builder.icon(icon.clone());
    }

    let _tray = tray_builder.build(app)?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    #[cfg(target_os = "linux")]
    if std::env::var_os("WEBKIT_DISABLE_DMABUF_RENDERER").is_none() {
        std::env::set_var("WEBKIT_DISABLE_DMABUF_RENDERER", "1");
    }
    let builder = tauri::Builder::default();
    #[cfg(not(any(target_os = "android", target_os = "ios")))]
    let builder = builder.plugin(tauri_plugin_single_instance::init(|app, argv, _cwd| {
        let parsed_view = relay::parse_single_instance_view(&argv);
        let port = app
            .try_state::<DesktopState>()
            .map(|state| state.port())
            .unwrap_or_else(initial_relay_port);
        let handle = app.clone();
        std::thread::spawn(move || {
            let _ = open_main_with_view(&handle, port, parsed_view);
        });
    }));
    builder
        .manage(DesktopState::new())
        .plugin(tauri_plugin_notification::init())
        .setup(|app| {
            let loaded_layout = load_island_layout_from_disk(app.handle());
            let loaded_prefs = load_desktop_prefs_for_app(app.handle());
            let _ = save_desktop_prefs_for_app(app.handle(), &loaded_prefs);
            let restore_island = loaded_prefs.island_enabled;
            let saved_scheme = loaded_prefs.color_scheme.clone();
            {
                let state = app.state::<DesktopState>();
                state.set_island_layout(loaded_layout);
                state.set_island_pinned(loaded_prefs.island_enabled);
                state.set_desktop_prefs(loaded_prefs);
            }
            let system_theme = app
                .get_webview_window(MAIN_LABEL)
                .and_then(|win| win.theme().ok());
            let startup_scheme =
                resolve_startup_color_scheme(saved_scheme.as_deref(), system_theme);
            apply_color_scheme_to_windows(app.handle(), startup_scheme);
            if let Some(main_win) = app.get_webview_window(MAIN_LABEL) {
                let _ = main_win.set_title(APP_WINDOW_TITLE);
                let _ = main_win.show();
            }
            for label in [ISLAND_LABEL, PET_LABEL] {
                if let Some(win) = app.get_webview_window(label) {
                    configure_transparent_overlay(&win);
                    #[cfg(target_os = "macos")]
                    {
                        let _ = win.set_visible_on_all_workspaces(true);
                    }
                }
            }
            #[cfg(target_os = "macos")]
            {
                let app_menu = build_macos_app_menu(app)?;
                app.set_menu(app_menu)?;
            }
            app.on_menu_event(|app_handle, event| {
                handle_app_menu_event(app_handle, event.id().as_ref());
            });
            build_tray(app)?;
            sync_tray_menu_states(app.handle());
            let port = app.state::<DesktopState>().port();
            let resource_dir = app.path().resource_dir().ok();
            std::thread::spawn(move || {
                let _ = ensure_windows_autostart_with_resource(port, resource_dir.as_deref());
                let _ = ensure_macos_autostart_with_resource(port, resource_dir.as_deref());
            });
            if restore_island {
                let island_handle = app.handle().clone();
                std::thread::spawn(move || {
                    for _ in 0..40 {
                        let st = island_handle.state::<DesktopState>();
                        if st.is_quitting() || !st.desktop_prefs().island_enabled {
                            return;
                        }
                        if probe_relay(port).ok {
                            let _ = show_island_window_internal(&island_handle, port, false);
                            return;
                        }
                        std::thread::sleep(Duration::from_millis(500));
                    }
                });
            }
            Ok(())
        })
        .on_window_event(|window, event| match event {
            WindowEvent::CloseRequested { api, .. } => {
                let app_handle = window.app_handle();
                let state = app_handle.state::<DesktopState>();
                if window.label() == MAIN_LABEL && state.close_to_tray() && !state.is_quitting() {
                    api.prevent_close();
                    notify_window_visibility_by_label(app_handle, MAIN_LABEL, false);
                    let _ = window.hide();
                    state.set_main_minimized(true);
                    maybe_auto_show_island_on_minimize(app_handle);
                    sync_tray_menu_states(app_handle);
                } else if window.label() == MAIN_LABEL {
                    shutdown_app(app_handle);
                } else if !state.is_quitting() {
                    api.prevent_close();
                    notify_window_visibility_by_label(app_handle, window.label(), false);
                    if window.label() == ISLAND_LABEL {
                        state.set_island_pinned(false);
                        state.set_island_show_requested(false);
                        state.set_island_cursor_ignored(false);
                        state.bump_island_show_generation();
                        let _ = window.set_ignore_cursor_events(false);
                        let _ = update_desktop_prefs_internal(
                            app_handle,
                            &DesktopPrefsPatch {
                                island_enabled: Some(false),
                                ..Default::default()
                            },
                        );
                    }
                    let _ = window.hide();
                    sync_tray_menu_states(app_handle);
                }
            }
            WindowEvent::Moved(_) if window.label() == ISLAND_LABEL => {
                let app_handle = window.app_handle().clone();
                let maybe_prev_seq = {
                    let state = app_handle.state::<DesktopState>();
                    if state.is_island_dragging() && !state.is_island_snapping() {
                        let prev = state.bump_island_move_seq().saturating_sub(1);
                        state.touch_island_move_time();
                        Some(prev)
                    } else {
                        None
                    }
                };
                if let Some(prev_seq) = maybe_prev_seq {
                    ensure_island_drag_watcher(app_handle, prev_seq);
                }
            }
            WindowEvent::Resized(_) | WindowEvent::Focused(_)
                if window.label() == MAIN_LABEL =>
            {
                let app_handle = window.app_handle();
                let state = app_handle.state::<DesktopState>();
                let is_min = window.is_minimized().unwrap_or(false);
                let is_visible = window.is_visible().unwrap_or(false);
                let was_min = state.is_main_minimized();
                if is_min && !was_min {
                    state.set_main_minimized(true);
                    notify_window_visibility_by_label(app_handle, MAIN_LABEL, false);
                    maybe_auto_show_island_on_minimize(app_handle);
                } else if !is_min
                    && is_visible
                    && was_min
                    && !matches!(event, WindowEvent::Focused(false))
                {
                    state.set_main_minimized(false);
                    notify_window_visibility_by_label(app_handle, MAIN_LABEL, true);
                    hide_island_if_unpinned(app_handle);
                }
            }
            WindowEvent::Focused(false) if window.label() == QUICK_PANEL_LABEL => {
                let app_handle = window.app_handle();
                notify_window_visibility_by_label(app_handle, QUICK_PANEL_LABEL, false);
                let _ = window.hide();
                sync_tray_menu_states(app_handle);
            }
            _ => {}
        })
        .invoke_handler(tauri::generate_handler![
            check_relay_health,
            get_desktop_info,
            set_relay_port,
            start_local_relay,
            open_quick_panel,
            toggle_quick_panel,
            toggle_dynamic_island,
            toggle_saber_pet,
            pet_start_drag,
            set_pet_hit_rect,
            island_start_drag,
            island_set_dock,
            island_get_dock,
            island_reset_position,
            set_island_hit_rect,
            show_island_menu,
            set_color_scheme,
            quit_app,
            set_auto_island_on_minimize,
            focus_main_window,
            send_native_notification,
            window_minimize,
            window_toggle_maximize,
            window_close,
            window_start_drag,
            island_renderer_ready,
            get_desktop_prefs,
            set_desktop_prefs,
            set_island_ignore_cursor,
            open_external_url
        ])
        .build(tauri::generate_context!())
        .expect("error while building Avalon desktop shell")
        .run(|app_handle, event| {
            let _ = app_handle;
            match event {
                tauri::RunEvent::Exit => {
                    stop_spawned_relay();
                }
                #[cfg(target_os = "macos")]
                tauri::RunEvent::Reopen { .. } => {
                    let should_open_main = app_handle
                        .get_webview_window(MAIN_LABEL)
                        .map(|win| {
                            !win.is_visible().unwrap_or(false)
                                || win.is_minimized().unwrap_or(false)
                        })
                        .unwrap_or(true);
                    if should_open_main {
                        let port = app_handle
                            .try_state::<DesktopState>()
                            .map(|state| state.port())
                            .unwrap_or_else(initial_relay_port);
                        let handle = app_handle.clone();
                        std::thread::spawn(move || {
                            let _ = open_main_with_view(&handle, port, None);
                        });
                    } else if let Some(win) = app_handle.get_webview_window(MAIN_LABEL) {
                        let _ = show_and_focus(&win);
                    }
                }
                _ => {}
            }
        });
}

#[cfg(test)]
mod island_dock_tests {
    use super::*;

    #[test]
    fn double_click_resumes_live_workspace_without_reloading_or_stealing_deep_links() {
        for current in [
            "http://127.0.0.1:8765/",
            "http://127.0.0.1:8765/?view=discussion&thread=sample",
            "http://localhost:8765/?view=gateway&gatewayTab=routes#details",
        ] {
            let url = Url::parse(current).unwrap();
            assert!(can_resume_main(&url, 8765, None));
            assert!(!can_resume_main(&url, 8765, Some("roundtable")));
            assert!(!can_resume_main(&url, 8766, None));
        }
        for current in [
            "tauri://localhost/",
            "http://tauri.localhost/",
            "http://127.0.0.1:8765/?island=1&dock=right",
            "http://127.0.0.1:8765/?panel=quick",
            "http://127.0.0.1:8765/?pet=1",
            "http://127.0.0.1:8765/?rail=1",
            "http://127.0.0.1:8765/api/healthz",
            "http://example.invalid:8765/",
        ] {
            assert!(!can_resume_main(&Url::parse(current).unwrap(), 8765, None));
        }
    }

    #[test]
    fn rail_snaps_by_visible_edge_and_target_monitor_at_mixed_dpi() {
        for s in [1.0, 1.25, 1.5, 2.0] {
            let hit = IslandHitRect { x: 0.0, y: 0.0, w: 176.0, h: 212.0 };
            let w = (176.0 * s) as i32;
            let h = (212.0 * s) as i32;
            for gx in [-2560, 0, 1920] {
                let work = (gx, -120, 2560, 1400);
                for offset in [0, 48, 460] {
                    let (right, x, y) = compute_island_snap_layout(
                        gx + 2560 - w - offset, 420, w, h, hit, work, s, 0.5);
                    assert_eq!((right.dock.as_str(), x, y), ("right", gx + 2560 - w, 420));
                    let (left, x, _) = compute_island_snap_layout(
                        gx + offset, 420, w, h, hit, work, s, 0.5);
                    assert_eq!((left.dock.as_str(), x), ("left", gx));
                }
                let (top, _, _) = compute_island_snap_layout(gx + 1150, -100, w, h, hit, work, s, 0.5);
                assert_eq!(top.dock, "top");
            }
        }
    }

    #[test]
    fn island_snap_handles_edges_and_multi_monitor_work_area() {
        let hit = IslandHitRect {
            x: 110.0,
            y: 4.0,
            w: 300.0,
            h: 52.0,
        };
        let work = (1920, 40, 2560, 1400);

        // Near left edge of secondary monitor: cx = 1740 + 260 = 2000 <= 1920 + 96
        let (left_layout, lx, ly) =
            compute_island_snap_layout(1740, 500, 520, 420, hit, work, 1.0, 0.5);
        assert_eq!(left_layout.dock, "left");
        assert_eq!(lx, 1920);
        assert!((40..=1020).contains(&ly));

        // Near right edge of secondary monitor: cx = 4150 + 260 = 4410 >= 4480 - 96
        let (right_layout, rx, ry) =
            compute_island_snap_layout(4150, 2000, 520, 420, hit, work, 1.0, 0.5);
        assert_eq!(right_layout.dock, "right");
        assert_eq!(rx, 1920 + 2560 - 520);
        assert_eq!(ry, 40 + 1400 - 420);

        // Middle of monitor -> snaps back to top-center
        let (top_layout, tx, ty) =
            compute_island_snap_layout(2600, 200, 520, 420, hit, work, 1.0, 0.5);
        assert_eq!(top_layout.dock, "top");
        assert_eq!(tx, 1920 + (2560 - 520) / 2);
        assert_eq!(ty, 46);
    }

    #[test]
    fn windows_logical_size_switches_compact_vs_expanded() {
        // Explicit expanded flag always returns full stage (even for short 68x149 expanded tabs)
        assert_eq!(
            compute_windows_island_logical_size("left", 68.0, 149.0, Some(true)),
            (ISLAND_STAGE_W, ISLAND_STAGE_H)
        );
        assert_eq!(
            compute_windows_island_logical_size("left", 68.0, 172.0, Some(false)),
            (68.0, 172.0)
        );
        // Side telemetry rail (158x248) preserves full unclipped width & height
        assert_eq!(
            compute_windows_island_logical_size("right", 158.0, 248.0, Some(false)),
            (158.0, 248.0)
        );
        assert_eq!(
            compute_windows_island_logical_size("top", 300.0, 62.0, Some(false)),
            (300.0, 92.0)
        );
        // Heuristic fallback when expanded is None
        assert_eq!(
            compute_windows_island_logical_size("left", 68.0, 172.0, None),
            (68.0, 172.0)
        );
        assert_eq!(
            compute_windows_island_logical_size("left", 260.0, 350.0, None),
            (ISLAND_STAGE_W, ISLAND_STAGE_H)
        );
        assert_eq!(
            compute_windows_island_logical_size("top", 300.0, 62.0, None),
            (300.0, 92.0)
        );
        assert_eq!(
            compute_windows_island_logical_size("top", 300.0, 92.0, None),
            (ISLAND_STAGE_W, ISLAND_STAGE_H)
        );
    }

    #[test]
    fn desktop_state_defaults_to_no_auto_island_and_idempotent_quit() {
        let state = DesktopState::new();
        assert!(state.auto_island_on_minimize());
        assert!(!state.is_quitting());
        assert!(state.begin_quitting());
        assert!(state.is_quitting());
        assert!(!state.begin_quitting());
    }

    #[test]
    fn pet_hit_rect_clamps_to_stage_bounds() {
        let normal = compute_pet_hit_rect(42.0, 80.0, Some(196.0), Some(220.0));
        assert_eq!(normal, PetHitRect { x: 32.0, y: 70.0, w: 216.0, h: 240.0 });

        let tiny = compute_pet_hit_rect(275.0, 363.0, Some(0.0), Some(0.0));
        assert_eq!(tiny, PetHitRect { x: 208.0, y: 296.0, w: 72.0, h: 72.0 });

        let nan_safe = compute_pet_hit_rect(f64::NAN, f64::INFINITY, None, None);
        assert!(nan_safe.x >= 0.0 && nan_safe.y >= 0.0);
        assert!(nan_safe.w >= PET_MIN_HIT_W && nan_safe.h >= PET_MIN_HIT_H);
        assert!(nan_safe.x + nan_safe.w <= PET_STAGE_W);
        assert!(nan_safe.y + nan_safe.h <= PET_STAGE_H);
    }

    #[test]
    fn island_drag_raii_guard_and_single_watcher_lock_never_stick() {
        let state = DesktopState::new();
        assert!(state.try_claim_drag_watcher());
        // Second concurrent claim must be rejected (no per-pixel thread storm).
        assert!(!state.try_claim_drag_watcher());
        state.set_island_dragging(true);
        {
            let _guard = IslandDragGuard { state: &state };
            assert!(state.is_island_dragging());
        }
        // Dropping guard unlocks both dragging and watcher state.
        assert!(!state.is_island_dragging());
        assert!(state.try_claim_drag_watcher());
        state.release_drag_watcher();
    }

    #[test]
    fn desktop_state_quiet_prefs_and_zero_white_frame_handshake_defaults() {
        let state = DesktopState::new();
        let prefs = state.desktop_prefs();
        assert!(!prefs.island_enabled);
        assert!(prefs.island_quiet_mode);
        assert!(prefs.close_to_tray);
        assert!(prefs.auto_launch_island_on_minimize);
        assert!(!prefs.auto_start_model_gateway);
        assert_eq!(prefs.model_gateway_port, relay::DEFAULT_MODEL_GATEWAY_PORT);
        assert!(!state.is_island_renderer_ready());
        assert!(!state.is_island_show_requested());
        assert!(!state.is_island_cursor_ignored());

        state.set_desktop_prefs(DesktopPrefs {
            island_enabled: true,
            island_quiet_mode: false,
            close_to_tray: false,
            auto_launch_island_on_minimize: false,
            auto_start_model_gateway: true,
            model_gateway_port: 8772,
            color_scheme: Some("light".to_string()),
            prefs_schema_version: 2,
        });
        assert!(!state.auto_island_on_minimize());
        assert!(!state.close_to_tray());
        assert!(state.desktop_prefs().auto_start_model_gateway);
        assert_eq!(state.desktop_prefs().model_gateway_port, 8772);
        assert_eq!(state.desktop_prefs().color_scheme.as_deref(), Some("light"));
        assert_eq!(state.bump_island_show_generation(), 1);
        assert_eq!(state.island_show_generation(), 1);
    }

    #[test]
    fn startup_color_scheme_respects_persisted_and_system_theme() {
        assert_eq!(resolve_startup_color_scheme(Some("light"), Some(Theme::Dark)), "light");
        assert_eq!(resolve_startup_color_scheme(Some("DARK"), Some(Theme::Light)), "dark");
        assert_eq!(resolve_startup_color_scheme(None, Some(Theme::Light)), "light");
        assert_eq!(resolve_startup_color_scheme(None, Some(Theme::Dark)), "dark");
        assert_eq!(resolve_startup_color_scheme(None, None), "dark");
        assert_eq!(resolve_startup_color_scheme(Some("invalid"), Some(Theme::Light)), "light");
    }

    #[test]
    fn island_cursor_hit_zone_and_single_watcher_guard() {
        let hit = IslandHitRect {
            x: 110.0,
            y: 4.0,
            w: 300.0,
            h: 52.0,
        };
        // Windows tight-window bounds: outer_position (700, 6), outer_size (300, 92), +/-4px pad
        assert!(is_cursor_inside_island_hit_zone(
            850.0, 50.0, 700, 6, 300, 92, hit, 1.0, true
        ));
        assert!(is_cursor_inside_island_hit_zone(
            696.0, 50.0, 700, 6, 300, 92, hit, 1.0, true
        ));
        assert!(!is_cursor_inside_island_hit_zone(
            690.0, 50.0, 700, 6, 300, 92, hit, 1.0, true
        ));

        // Non-Windows full-stage bounds at 2x HiDPI: capsule spans x=[220..820], y=[8..112] inside win at (1000, 0)
        assert!(is_cursor_inside_island_hit_zone(
            1400.0, 60.0, 1000, 0, 1040, 840, hit, 2.0, false
        ));
        assert!(!is_cursor_inside_island_hit_zone(
            1050.0, 60.0, 1000, 0, 1040, 840, hit, 2.0, false
        ));
        assert!(!is_cursor_inside_island_hit_zone(
            f64::NAN, 60.0, 1000, 0, 1040, 840, hit, 1.0, true
        ));

        // Single-instance RAII cursor watcher lock never sticks
        let state = DesktopState::new();
        assert!(state.try_claim_cursor_watcher());
        assert!(!state.try_claim_cursor_watcher());
        {
            let _guard = IslandCursorWatcherGuard { state: &state };
        }
        assert!(state.try_claim_cursor_watcher());
        state.release_cursor_watcher();
    }

    #[test]
    fn external_url_allowlist_and_relay_origin_guardrails() {
        assert!(validate_external_https_url("https://github.com/avalon-relaydesk/avalon-relaydesk").is_ok());
        assert!(validate_external_https_url("https://platform.openai.com/api-keys").is_ok());
        assert!(validate_external_https_url("http://github.com/avalon-relaydesk").is_err());
        assert!(validate_external_https_url("file:///C:/Windows/win.ini").is_err());
        assert!(validate_external_https_url("cmd://calc").is_err());
        assert!(validate_external_https_url("javascript:alert(1)").is_err());
        assert!(validate_external_https_url("https://evil.example/phish").is_err());
        assert!(validate_external_https_url("https://user:pass@github.com/").is_err());

        let ok_origin = Url::parse("http://127.0.0.1:8765/index.html").unwrap();
        let bad_port = Url::parse("http://127.0.0.1:8771/v1/models").unwrap();
        let bad_host = Url::parse("http://evil.example:8765/").unwrap();
        assert!(is_allowed_relay_origin(&ok_origin, 8765));
        assert!(!is_allowed_relay_origin(&bad_port, 8765));
        assert!(!is_allowed_relay_origin(&bad_host, 8765));
    }
}
