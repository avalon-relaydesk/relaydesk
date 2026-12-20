const APP_COMMANDS: &[&str] = &[
    "check_relay_health",
    "get_desktop_info",
    "set_relay_port",
    "start_local_relay",
    "open_quick_panel",
    "toggle_quick_panel",
    "toggle_dynamic_island",
    "toggle_saber_pet",
    "pet_start_drag",
    "set_pet_hit_rect",
    "island_start_drag",
    "island_set_dock",
    "island_get_dock",
    "island_reset_position",
    "set_island_hit_rect",
    "show_island_menu",
    "set_color_scheme",
    "quit_app",
    "set_auto_island_on_minimize",
    "focus_main_window",
    "send_native_notification",
    "window_minimize",
    "window_toggle_maximize",
    "window_close",
    "window_start_drag",
    "island_renderer_ready",
    "get_desktop_prefs",
    "set_desktop_prefs",
    "set_island_ignore_cursor",
    "open_external_url",
];

fn main() {
    // The desktop binary links the rlib. MinGW's automatic DLL export of
    // dependency internals can overflow the 16-bit PE export ordinal table.
    // Keep explicit exports, leaving MSVC and mobile targets untouched.
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows")
        && std::env::var("CARGO_CFG_TARGET_ENV").as_deref() == Ok("gnu")
    {
        println!("cargo:rustc-cdylib-link-arg=-Wl,--exclude-all-symbols");
    }
    tauri_build::try_build(
        tauri_build::Attributes::new()
            .app_manifest(tauri_build::AppManifest::new().commands(APP_COMMANDS)),
    )
    .expect("failed to run tauri-build");
}
