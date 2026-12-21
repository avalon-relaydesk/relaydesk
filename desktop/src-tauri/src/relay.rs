use std::ffi::OsStr;
use std::fs::{self, OpenOptions};
use std::io::{ErrorKind, Read, Write};
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const DEFAULT_RELAY_HOST: &str = "127.0.0.1";
pub const DEFAULT_RELAY_PORT: u16 = 8765;
pub const DEFAULT_MODEL_GATEWAY_PORT: u16 = 8771;
pub const DEFAULT_MCP_PORT: u16 = 8775;
pub const DEFAULT_PEER_PORT: u16 = 8768;
pub const DEFAULT_SABER_PORT: u16 = 8779;
pub const APP_VERSION: &str = "3.5.4";
pub const PROBE_TIMEOUT_MS: u64 = 1500;
pub const DESKTOP_PREFS_FILENAME: &str = "desktop-prefs.json";
pub const DESKTOP_PREFS_SCHEMA_VERSION: u32 = 2;
pub const ISLAND_READY_FALLBACK_TIMEOUT_MS: u64 = 2500;

static PREFS_TMP_SEQ: AtomicU64 = AtomicU64::new(0);

const MAX_AUTO_RESTARTS: u32 = 4;
const STABLE_UPTIME_RESET_SECS: u64 = 60;
const STDERR_LOG_MAX_BYTES: u64 = 512 * 1024;
const GRACEFUL_STOP_TIMEOUT_MS: u64 = 2500;
const IMMEDIATE_CRASH_CHECK_MS: u64 = 220;

#[cfg(target_os = "windows")]
mod win_job {
    use std::ffi::c_void;
    use std::mem::{size_of, zeroed};
    use std::os::windows::io::AsRawHandle;
    use std::process::Child;
    use std::ptr::{null, null_mut};

    const JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS: u32 = 9;
    pub const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x0000_2000;

    #[repr(C)]
    struct JobObjectBasicLimitInformation {
        per_process_user_time_limit: i64,
        per_job_user_time_limit: i64,
        limit_flags: u32,
        minimum_working_set_size: usize,
        maximum_working_set_size: usize,
        active_process_limit: u32,
        affinity: usize,
        priority_class: u32,
        scheduling_class: u32,
    }

    #[repr(C)]
    struct IoCounters {
        read_operation_count: u64,
        write_operation_count: u64,
        other_operation_count: u64,
        read_transfer_count: u64,
        write_transfer_count: u64,
        other_transfer_count: u64,
    }

    #[repr(C)]
    struct JobObjectExtendedLimitInformation {
        basic_limit_information: JobObjectBasicLimitInformation,
        io_info: IoCounters,
        process_memory_limit: usize,
        job_memory_limit: usize,
        peak_process_memory_used: usize,
        peak_job_memory_used: usize,
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn CreateJobObjectW(lp_job_attributes: *mut c_void, lp_name: *const u16) -> *mut c_void;
        fn SetInformationJobObject(
            h_job: *mut c_void,
            job_object_information_class: u32,
            lp_job_object_information: *const c_void,
            cb_job_object_information_length: u32,
        ) -> i32;
        fn AssignProcessToJobObject(h_job: *mut c_void, h_process: *mut c_void) -> i32;
        fn TerminateJobObject(h_job: *mut c_void, u_exit_code: u32) -> i32;
        fn CloseHandle(h_object: *mut c_void) -> i32;
    }

    pub struct WinJobObject {
        handle: *mut c_void,
    }

    // SAFETY: Win32 kernel job handles are thread-safe to move across threads
    // and are owned exclusively behind a Mutex until CloseHandle in Drop.
    unsafe impl Send for WinJobObject {}

    impl WinJobObject {
        pub fn new_kill_on_close() -> Result<Self, String> {
            // SAFETY: NULL attributes and NULL name allocate an anonymous job object.
            let handle = unsafe { CreateJobObjectW(null_mut(), null()) };
            if handle.is_null() {
                return Err(format!(
                    "CreateJobObjectW failed: {}",
                    std::io::Error::last_os_error()
                ));
            }
            // SAFETY: All-zero initialization is valid for POD C limit struct.
            let mut info: JobObjectExtendedLimitInformation = unsafe { zeroed() };
            info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = unsafe {
                SetInformationJobObject(
                    handle,
                    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                    (&info as *const JobObjectExtendedLimitInformation).cast::<c_void>(),
                    size_of::<JobObjectExtendedLimitInformation>() as u32,
                )
            };
            if ok == 0 {
                let err = std::io::Error::last_os_error();
                unsafe {
                    let _ = CloseHandle(handle);
                }
                return Err(format!("SetInformationJobObject failed: {err}"));
            }
            Ok(Self { handle })
        }

        pub fn assign_child(&self, child: &Child) -> Result<(), String> {
            let proc_handle = child.as_raw_handle();
            let ok = unsafe { AssignProcessToJobObject(self.handle, proc_handle) };
            if ok == 0 {
                return Err(format!(
                    "AssignProcessToJobObject failed: {}",
                    std::io::Error::last_os_error()
                ));
            }
            Ok(())
        }

        pub fn terminate(&self, exit_code: u32) {
            if !self.handle.is_null() {
                unsafe {
                    let _ = TerminateJobObject(self.handle, exit_code);
                }
            }
        }
    }

    impl Drop for WinJobObject {
        fn drop(&mut self) {
            if !self.handle.is_null() {
                unsafe {
                    let _ = CloseHandle(self.handle);
                }
                self.handle = null_mut();
            }
        }
    }
}

struct ManagedRelay {
    child: Child,
    #[cfg(target_os = "windows")]
    job: Option<win_job::WinJobObject>,
    started_at: Instant,
    stderr_log: Option<PathBuf>,
}

#[derive(Default)]
struct RelaySupervisor {
    managed: Option<ManagedRelay>,
    generation: u64,
    shutting_down: bool,
    restart_attempts: u32,
}

static RELAY_SUPERVISOR: OnceLock<Mutex<RelaySupervisor>> = OnceLock::new();
static RELAY_START_LOCK: OnceLock<Mutex<()>> = OnceLock::new();

fn supervisor_slot() -> &'static Mutex<RelaySupervisor> {
    RELAY_SUPERVISOR.get_or_init(|| Mutex::new(RelaySupervisor::default()))
}

fn start_mutex() -> &'static Mutex<()> {
    RELAY_START_LOCK.get_or_init(|| Mutex::new(()))
}

pub const ALLOWED_VIEWS: &[&str] = &[
    "discussion",
    "desk",
    "roundtable",
    "team",
    "allowances",
    "gateway",
    "library",
    "connections",
    "artifacts",
    "extensions",
    "agents",
    "activity",
    "grants",
];

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct RelayHealth {
    pub ok: bool,
    pub reachable: bool,
    pub authenticated: bool,
    pub host: String,
    pub port: u16,
    pub url: String,
    pub status_code: Option<u16>,
    pub latency_ms: u64,
    pub state: String,
    pub message: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct DesktopInfo {
    pub runtime: String,
    pub os: String,
    pub arch: String,
    pub version: String,
    pub relay_port: u16,
    pub relay_url: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_view: Option<String>,
    pub frameless: bool,
    pub theme: String,
    pub island_supported: bool,
    pub pet_supported: bool,
    pub minimize_to_island: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct StartRelayResult {
    pub started: bool,
    pub method: String,
    pub port: u16,
    pub message: String,
}

fn default_model_gateway_port() -> u16 {
    DEFAULT_MODEL_GATEWAY_PORT
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct DesktopPrefs {
    pub island_enabled: bool,
    pub island_quiet_mode: bool,
    pub close_to_tray: bool,
    pub auto_launch_island_on_minimize: bool,
    #[serde(default)]
    pub auto_start_model_gateway: bool,
    #[serde(default = "default_model_gateway_port")]
    pub model_gateway_port: u16,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub color_scheme: Option<String>,
    #[serde(default)]
    pub prefs_schema_version: u32,
}

impl Default for DesktopPrefs {
    fn default() -> Self {
        Self {
            island_enabled: false,
            island_quiet_mode: true,
            close_to_tray: true,
            auto_launch_island_on_minimize: true,
            auto_start_model_gateway: false,
            model_gateway_port: DEFAULT_MODEL_GATEWAY_PORT,
            color_scheme: None,
            prefs_schema_version: DESKTOP_PREFS_SCHEMA_VERSION,
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct DesktopPrefsPatch {
    #[serde(alias = "islandEnabled", alias = "island_visible_pref")]
    pub island_enabled: Option<bool>,
    #[serde(alias = "islandQuietMode")]
    pub island_quiet_mode: Option<bool>,
    #[serde(alias = "closeToTray")]
    pub close_to_tray: Option<bool>,
    #[serde(
        alias = "autoLaunchIslandOnMinimize",
        alias = "auto_island_on_minimize",
        alias = "autoIslandOnMinimize"
    )]
    pub auto_launch_island_on_minimize: Option<bool>,
    #[serde(alias = "autoStartModelGateway")]
    pub auto_start_model_gateway: Option<bool>,
    #[serde(alias = "modelGatewayPort")]
    pub model_gateway_port: Option<u16>,
    #[serde(alias = "colorScheme")]
    pub color_scheme: Option<String>,
}

pub fn normalize_color_scheme(raw: Option<&str>) -> Option<String> {
    let clean = raw?.trim();
    if clean.eq_ignore_ascii_case("light") {
        Some("light".to_string())
    } else if clean.eq_ignore_ascii_case("dark") {
        Some("dark".to_string())
    } else {
        None
    }
}

impl DesktopPrefs {
    pub fn apply_patch(&mut self, patch: &DesktopPrefsPatch) {
        if let Some(v) = patch.island_enabled {
            self.island_enabled = v;
        }
        if let Some(v) = patch.island_quiet_mode {
            self.island_quiet_mode = v;
        }
        if let Some(v) = patch.close_to_tray {
            self.close_to_tray = v;
        }
        if let Some(v) = patch.auto_launch_island_on_minimize {
            self.auto_launch_island_on_minimize = v;
        }
        if let Some(v) = patch.auto_start_model_gateway {
            self.auto_start_model_gateway = v;
        }
        if let Some(port) = patch.model_gateway_port {
            if port > 0 {
                self.model_gateway_port = port;
            }
        }
        if let Some(ref raw_scheme) = patch.color_scheme {
            if let Some(clean) = normalize_color_scheme(Some(raw_scheme.as_str())) {
                self.color_scheme = Some(clean);
            }
        }
    }
}

pub fn initial_relay_port() -> u16 {
    std::env::var("AVALON_RELAY_PORT")
        .ok()
        .and_then(|raw| raw.trim().parse::<u16>().ok())
        .filter(|&port| port > 0)
        .unwrap_or(DEFAULT_RELAY_PORT)
}

pub fn initial_peer_port(relay_port: u16) -> u16 {
    let candidate = std::env::var("AVALON_PEER_PORT")
        .ok()
        .and_then(|raw| raw.trim().parse::<u16>().ok())
        .filter(|&port| port > 0)
        .unwrap_or(DEFAULT_PEER_PORT);
    if candidate == relay_port {
        if relay_port < u16::MAX {
            relay_port + 1
        } else {
            DEFAULT_PEER_PORT
        }
    } else {
        candidate
    }
}

fn lan_peer_disabled() -> bool {
    std::env::var("AVALON_DISABLE_LAN_PEER")
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false)
}

pub fn initial_saber_port(relay_port: u16, peer_port: Option<u16>) -> u16 {
    let mut candidate = std::env::var("AVALON_SABER_PORT")
        .ok()
        .and_then(|raw| raw.trim().parse::<u16>().ok())
        .filter(|&port| port > 0)
        .unwrap_or(DEFAULT_SABER_PORT);
    for _ in 0..8 {
        let collides = candidate == relay_port
            || candidate == DEFAULT_MCP_PORT
            || peer_port == Some(candidate);
        if !collides {
            return candidate;
        }
        candidate = if candidate < u16::MAX {
            candidate + 1
        } else {
            DEFAULT_SABER_PORT
        };
    }
    DEFAULT_SABER_PORT
}

fn saber_disabled() -> bool {
    std::env::var("AVALON_DISABLE_SABER")
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false)
}

pub fn normalize_port(port: Option<u16>, fallback: u16) -> Result<u16, String> {
    let resolved = port.unwrap_or(fallback);
    if resolved == 0 {
        return Err("端口号必须在 1 到 65535 之间".to_string());
    }
    Ok(resolved)
}

pub fn sanitize_view(view: Option<&str>) -> Option<&'static str> {
    let raw = view?.trim();
    ALLOWED_VIEWS
        .iter()
        .copied()
        .find(|&candidate| candidate.eq_ignore_ascii_case(raw))
        .map(|name| if name == "team" { "grants" } else { name })
}

pub fn parse_single_instance_view(argv: &[String]) -> Option<&'static str> {
    let mut iter = argv.iter().skip(1);
    while let Some(arg) = iter.next() {
        let trimmed = arg.trim();
        if trimmed
            .as_bytes()
            .get(..7)
            .map(|prefix| prefix.eq_ignore_ascii_case(b"--view="))
            .unwrap_or(false)
        {
            if let Some(clean) = sanitize_view(Some(&trimmed[7..])) {
                return Some(clean);
            }
        } else if trimmed.eq_ignore_ascii_case("--view") {
            if let Some(next) = iter.next() {
                if let Some(clean) = sanitize_view(Some(next)) {
                    return Some(clean);
                }
            }
        }
    }
    None
}

pub fn relay_base_url(port: u16) -> String {
    format!("http://{DEFAULT_RELAY_HOST}:{port}")
}

pub fn relay_view_url(port: u16, view: Option<&str>, compact: bool) -> String {
    let base = relay_base_url(port);
    let clean_view = sanitize_view(view);
    match (clean_view, compact) {
        (Some(v), true) => format!("{base}/?view={v}&compact=1"),
        (Some(v), false) => format!("{base}/?view={v}"),
        (None, true) => format!("{base}/?compact=1"),
        (None, false) => format!("{base}/"),
    }
}

pub fn sanitize_island_dock(dock: Option<&str>) -> &'static str {
    match dock.map(|raw| raw.trim()) {
        Some(mode) if mode.eq_ignore_ascii_case("left") => "left",
        Some(mode) if mode.eq_ignore_ascii_case("right") => "right",
        _ => "top",
    }
}

#[allow(dead_code)]
pub fn relay_island_url(port: u16) -> String {
    format!("{}/?island=1", relay_base_url(port))
}

pub fn relay_island_url_with_dock(port: u16, dock: &str) -> String {
    let clean = sanitize_island_dock(Some(dock));
    format!("{}/?island=1&dock={clean}", relay_base_url(port))
}

pub fn relay_pet_url(port: u16) -> String {
    format!("{}/?pet=1", relay_base_url(port))
}

pub fn should_auto_show_island_on_minimize(
    auto_island_on_minimize: bool,
    island_visible: bool,
    quitting: bool,
) -> bool {
    auto_island_on_minimize && !island_visible && !quitting
}

pub fn should_auto_hide_island_on_restore(
    island_visible: bool,
    island_pinned: bool,
    quitting: bool,
) -> bool {
    island_visible && !island_pinned && !quitting
}

pub fn should_reveal_island_on_ready(
    show_requested: bool,
    island_enabled: bool,
    quitting: bool,
) -> bool {
    !quitting && (show_requested || island_enabled)
}

pub fn should_reveal_island_on_fallback(
    show_requested: bool,
    user_explicit: bool,
    page_loaded: bool,
    renderer_ready: bool,
    quitting: bool,
) -> bool {
    !quitting && show_requested && user_explicit && page_loaded && !renderer_ready
}

pub fn build_desktop_info(port: u16, minimize_to_island: bool) -> DesktopInfo {
    DesktopInfo {
        runtime: "tauri-v2".to_string(),
        os: std::env::consts::OS.to_string(),
        arch: std::env::consts::ARCH.to_string(),
        version: APP_VERSION.to_string(),
        relay_port: port,
        relay_url: relay_base_url(port),
        target_view: None,
        frameless: false,
        theme: "sanctuary-dark".to_string(),
        island_supported: true,
        pet_supported: true,
        minimize_to_island,
    }
}

pub fn parse_http_status_code(response_head: &str) -> Option<u16> {
    let first_line = response_head.lines().next()?.trim();
    let mut parts = first_line.split_whitespace();
    let proto = parts.next()?;
    if !proto.starts_with("HTTP/") {
        return None;
    }
    parts.next()?.parse::<u16>().ok()
}

struct HttpProbeResponse {
    status_code: Option<u16>,
    headers_lower: String,
    body: String,
    latency_ms: u64,
}

enum ProbeIoError {
    ConnectFailed(u64),
    WriteFailed(u64),
}

fn find_header_end(buf: &[u8]) -> Option<(usize, usize)> {
    if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
        return Some((pos, 4));
    }
    if let Some(pos) = buf.windows(2).position(|w| w == b"\n\n") {
        return Some((pos, 2));
    }
    None
}

fn parse_content_length(headers_lower: &str) -> Option<usize> {
    for line in headers_lower.lines() {
        if let Some(rest) = line.strip_prefix("content-length:") {
            if let Ok(len) = rest.trim().parse::<usize>() {
                return Some(len);
            }
        }
    }
    None
}

fn send_http_probe(port: u16, path: &str, timeout: Duration) -> Result<HttpProbeResponse, ProbeIoError> {
    let addr = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), port);
    let started = Instant::now();

    let mut stream = TcpStream::connect_timeout(&addr, timeout)
        .map_err(|_| ProbeIoError::ConnectFailed(started.elapsed().as_millis() as u64))?;

    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));

    let request = format!(
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept: application/json\r\nConnection: close\r\nUser-Agent: AvalonDesktop/{APP_VERSION}\r\n\r\n"
    );

    if stream.write_all(request.as_bytes()).is_err() {
        return Err(ProbeIoError::WriteFailed(
            started.elapsed().as_millis() as u64,
        ));
    }

    let mut raw = Vec::with_capacity(1024);
    let mut chunk = [0u8; 1024];
    let mut expected_total: Option<usize> = None;
    while raw.len() < 8192 {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                raw.extend_from_slice(&chunk[..n]);
                if expected_total.is_none() {
                    if let Some((head_end, sep_len)) = find_header_end(&raw) {
                        let head_lower = String::from_utf8_lossy(&raw[..head_end]).to_ascii_lowercase();
                        if let Some(content_len) = parse_content_length(&head_lower) {
                            expected_total = Some(head_end + sep_len + content_len);
                        }
                    }
                }
                if let Some(total) = expected_total {
                    if raw.len() >= total {
                        break;
                    }
                }
            }
            Err(err)
                if matches!(
                    err.kind(),
                    ErrorKind::WouldBlock | ErrorKind::TimedOut | ErrorKind::Interrupted
                ) =>
            {
                break;
            }
            Err(_) => break,
        }
    }

    let latency_ms = started.elapsed().as_millis() as u64;
    let (head_slice, body_slice) = if let Some((head_end, sep_len)) = find_header_end(&raw) {
        (&raw[..head_end], &raw[head_end + sep_len..])
    } else {
        (raw.as_slice(), &[][..])
    };
    let head = String::from_utf8_lossy(head_slice);
    let status_code = parse_http_status_code(&head);
    let headers_lower = head.to_ascii_lowercase();
    let body = String::from_utf8_lossy(body_slice).into_owned();

    Ok(HttpProbeResponse {
        status_code,
        headers_lower,
        body,
        latency_ms,
    })
}

fn has_avalon_json_header(headers_lower: &str) -> bool {
    headers_lower.lines().any(|line| {
        if let Some(val) = line.strip_prefix("content-type:") {
            val.trim().starts_with("application/json")
        } else if line.starts_with("x-avalon-service:") {
            true
        } else if let Some(val) = line.strip_prefix("content-security-policy:") {
            val.contains("ipc.localhost")
        } else {
            false
        }
    })
}

pub fn is_valid_avalon_healthz_response(status: u16, headers_lower: &str, body: &str) -> bool {
    if status != 200 {
        return false;
    }
    let Ok(parsed) = serde_json::from_str::<Value>(body.trim()) else {
        return false;
    };
    let Some(obj) = parsed.as_object() else {
        return false;
    };
    let ok_flag = obj.get("ok").and_then(Value::as_bool) == Some(true);
    if !ok_flag {
        return false;
    }
    let service_match = obj
        .get("service")
        .and_then(Value::as_str)
        .map(|s| s.eq_ignore_ascii_case("avalon-relaydesk") || s.eq_ignore_ascii_case("avalon"))
        .unwrap_or(false);
    let header_match = headers_lower.lines().any(|line| {
        line.strip_prefix("x-avalon-service:")
            .map(|v| v.trim().starts_with("avalon"))
            .unwrap_or(false)
    });
    service_match || header_match
}

pub fn verify_avalon_api_me_response(status: u16, headers_lower: &str, body: &str) -> Option<bool> {
    if status != 200 && status != 401 {
        return None;
    }
    if !has_avalon_json_header(headers_lower) {
        return None;
    }
    let Ok(parsed) = serde_json::from_str::<Value>(body.trim()) else {
        return None;
    };
    let obj = parsed.as_object()?;
    match status {
        200 => {
            let has_id = obj
                .get("id")
                .and_then(Value::as_str)
                .map(|s| !s.trim().is_empty())
                .unwrap_or(false);
            let has_shape = obj.contains_key("features")
                || obj.contains_key("members")
                || obj.contains_key("is_owner")
                || obj.contains_key("scopes");
            if has_id && has_shape {
                Some(true)
            } else {
                None
            }
        }
        401 => {
            let has_error = obj
                .get("error")
                .and_then(Value::as_str)
                .map(|s| !s.trim().is_empty())
                .unwrap_or(false);
            if has_error {
                Some(false)
            } else {
                None
            }
        }
        _ => None,
    }
}

pub fn probe_relay(port: u16) -> RelayHealth {
    let url = relay_base_url(port);
    let timeout = Duration::from_millis(PROBE_TIMEOUT_MS);

    let healthz_resp = match send_http_probe(port, "/healthz", timeout) {
        Ok(resp) => resp,
        Err(ProbeIoError::ConnectFailed(latency_ms)) => {
            return RelayHealth {
                ok: false,
                reachable: false,
                authenticated: false,
                host: DEFAULT_RELAY_HOST.to_string(),
                port,
                url,
                status_code: None,
                latency_ms,
                state: "offline".to_string(),
                message: format!("本机 Avalon 中继未运行（127.0.0.1:{port} 不可达）"),
            };
        }
        Err(ProbeIoError::WriteFailed(latency_ms)) => {
            return RelayHealth {
                ok: false,
                reachable: true,
                authenticated: false,
                host: DEFAULT_RELAY_HOST.to_string(),
                port,
                url,
                status_code: None,
                latency_ms,
                state: "degraded".to_string(),
                message: "已连接本地端口，但发送健康探针失败".to_string(),
            };
        }
    };

    if let Some(code) = healthz_resp.status_code {
        if is_valid_avalon_healthz_response(code, &healthz_resp.headers_lower, &healthz_resp.body) {
            return RelayHealth {
                ok: true,
                reachable: true,
                authenticated: false,
                host: DEFAULT_RELAY_HOST.to_string(),
                port,
                url,
                status_code: Some(code),
                latency_ms: healthz_resp.latency_ms,
                state: "online".to_string(),
                message: format!(
                    "本机 Avalon 中继在线（/healthz HTTP 200 · {} ms）",
                    healthz_resp.latency_ms
                ),
            };
        }
    }

    // Fallback to /api/me for legacy Avalon servers without /healthz (strictly 200/401 + Avalon JSON).
    let me_resp = match send_http_probe(port, "/api/me", timeout) {
        Ok(resp) => resp,
        Err(ProbeIoError::ConnectFailed(latency_ms)) | Err(ProbeIoError::WriteFailed(latency_ms)) => {
            return RelayHealth {
                ok: false,
                reachable: true,
                authenticated: false,
                host: DEFAULT_RELAY_HOST.to_string(),
                port,
                url,
                status_code: healthz_resp.status_code,
                latency_ms,
                state: "degraded".to_string(),
                message: format!("端口 {port} 已连接，但 /api/me 健康探针失败"),
            };
        }
    };

    let latency_ms = me_resp.latency_ms;
    match me_resp.status_code {
        Some(code) => {
            if let Some(authenticated) =
                verify_avalon_api_me_response(code, &me_resp.headers_lower, &me_resp.body)
            {
                if authenticated {
                    RelayHealth {
                        ok: true,
                        reachable: true,
                        authenticated: true,
                        host: DEFAULT_RELAY_HOST.to_string(),
                        port,
                        url,
                        status_code: Some(code),
                        latency_ms,
                        state: "online".to_string(),
                        message: format!("本机 Avalon 中继在线（HTTP 200 · {latency_ms} ms）"),
                    }
                } else {
                    RelayHealth {
                        ok: true,
                        reachable: true,
                        authenticated: false,
                        host: DEFAULT_RELAY_HOST.to_string(),
                        port,
                        url,
                        status_code: Some(code),
                        latency_ms,
                        state: "auth_required".to_string(),
                        message: format!("本机 Avalon 中继在线，等待工作区登录（{latency_ms} ms）"),
                    }
                }
            } else {
                RelayHealth {
                    ok: false,
                    reachable: true,
                    authenticated: false,
                    host: DEFAULT_RELAY_HOST.to_string(),
                    port,
                    url,
                    status_code: Some(code),
                    latency_ms,
                    state: "degraded".to_string(),
                    message: format!(
                        "端口 {port} 返回 HTTP {code}，但非 Avalon 中继响应（已拒绝误判存活）"
                    ),
                }
            }
        }
        None => RelayHealth {
            ok: false,
            reachable: true,
            authenticated: false,
            host: DEFAULT_RELAY_HOST.to_string(),
            port,
            url,
            status_code: None,
            latency_ms,
            state: "degraded".to_string(),
            message: format!("端口 {port} 有服务监听，但未返回有效 HTTP 响应"),
        },
    }
}

fn is_avalon_repo(dir: &Path) -> bool {
    dir.join("desk").join("server.py").is_file()
}

pub fn allow_dev_repo_fallback() -> bool {
    #[cfg(debug_assertions)]
    {
        let explicit_off = std::env::var("AVALON_DEV_REPO")
            .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "0" | "false" | "no"))
            .unwrap_or(false);
        cfg!(debug_assertions) && !explicit_off
    }
    #[cfg(not(debug_assertions))]
    {
        // Release builds strictly forbid AVALON_DEV_REPO or CWD traversal overrides.
        false
    }
}

fn dev_repo_override() -> Option<PathBuf> {
    #[cfg(debug_assertions)]
    {
        std::env::var("AVALON_DEV_REPO")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| {
                !s.is_empty()
                    && !matches!(
                        s.to_ascii_lowercase().as_str(),
                        "0" | "1" | "true" | "false" | "yes" | "no"
                    )
            })
            .map(PathBuf::from)
    }
    #[cfg(not(debug_assertions))]
    {
        None
    }
}

pub fn find_repo_root_from_candidates(
    avalon_home: Option<&Path>,
    resource_dir: Option<&Path>,
    exe_dir: Option<&Path>,
    cwd: Option<&Path>,
    allow_dev_fallback: bool,
) -> Option<PathBuf> {
    // Packaged runtime priority: Tauri resource_dir() first (cannot be hijacked by env/CWD).
    if let Some(res_dir) = resource_dir {
        for candidate in [res_dir.to_path_buf(), res_dir.join("resources")] {
            if is_avalon_repo(&candidate) {
                return Some(candidate);
            }
        }
    }

    if let Some(custom) = avalon_home {
        if is_avalon_repo(custom) {
            return Some(custom.to_path_buf());
        }
    }

    // Next: executable directory and its resources subdirectory (NSIS flattened install / portable / macOS .app).
    if let Some(dir) = exe_dir {
        let mut exe_candidates = vec![dir.to_path_buf(), dir.join("resources")];
        if let Some(parent) = dir.parent() {
            exe_candidates.push(parent.join("Resources"));
        }
        for candidate in exe_candidates {
            if is_avalon_repo(&candidate) {
                return Some(candidate);
            }
        }
        if allow_dev_fallback {
            let mut cursor = dir.parent();
            while let Some(parent) = cursor {
                if is_avalon_repo(parent) {
                    return Some(parent.to_path_buf());
                }
                cursor = parent.parent();
            }
        }
    }

    // Only allow CWD / ancestor traversal in development mode; release bundles never trust CWD.
    if allow_dev_fallback {
        if let Some(dir) = cwd {
            let mut cursor = Some(dir);
            while let Some(cur) = cursor {
                if is_avalon_repo(cur) {
                    return Some(cur.to_path_buf());
                }
                cursor = cur.parent();
            }
        }
    }

    None
}

pub fn find_repo_root_with_resource(resource_dir: Option<&Path>) -> Option<PathBuf> {
    let avalon_home = dev_repo_override().or_else(|| {
        std::env::var("AVALON_HOME")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
    });
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf));
    let cwd = std::env::current_dir().ok();
    find_repo_root_from_candidates(
        avalon_home.as_deref(),
        resource_dir,
        exe_dir.as_deref(),
        cwd.as_deref(),
        allow_dev_repo_fallback(),
    )
}

#[allow(dead_code)]
pub fn find_repo_root() -> Option<PathBuf> {
    find_repo_root_with_resource(None)
}

#[allow(dead_code)]
fn macos_python_candidates(repo: &Path, home: Option<&str>) -> Vec<PathBuf> {
    let mut candidates = vec![repo.join("python").join("bin").join("python3")];
    if let Some(home_dir) = home.map(str::trim).filter(|s| !s.is_empty()) {
        candidates.push(
            PathBuf::from(home_dir)
                .join("Library")
                .join("Application Support")
                .join("Avalon")
                .join(".venv")
                .join("bin")
                .join("python3"),
        );
    }
    candidates.extend([
        repo.join(".venv").join("bin").join("python3"),
        repo.join(".venv").join("bin").join("python"),
        repo.join(".mcp-venv").join("bin").join("python3"),
        repo.join(".mcp-venv").join("bin").join("python"),
        repo.join(".saber-venv").join("bin").join("python3"),
        repo.join(".saber-venv").join("bin").join("python"),
        PathBuf::from("/opt/homebrew/bin/python3"),
        PathBuf::from("/usr/local/bin/python3"),
        PathBuf::from("/Library/Frameworks/Python.framework/Versions/Current/bin/python3"),
    ]);
    candidates
}

#[allow(dead_code)]
pub fn build_macos_augmented_path(existing_path: Option<&str>, home: Option<&str>) -> String {
    let mut entries: Vec<String> = Vec::new();
    let mut push_unique = |dir: String| {
        let trimmed = dir.trim();
        if !trimmed.is_empty() && !entries.iter().any(|existing| existing == trimmed) {
            entries.push(trimmed.to_string());
        }
    };
    push_unique("/opt/homebrew/bin".to_string());
    push_unique("/opt/homebrew/sbin".to_string());
    push_unique("/usr/local/bin".to_string());
    if let Some(home_dir) = home.map(str::trim).filter(|s| !s.is_empty()) {
        let base = home_dir.trim_end_matches('/');
        push_unique(format!("{base}/.local/bin"));
        push_unique(format!("{base}/.cargo/bin"));
    }
    if let Some(current) = existing_path {
        for segment in current.split(':') {
            push_unique(segment.to_string());
        }
    }
    entries.join(":")
}

// Standalone Windows distributions keep the interpreter and the two Python
// packages together in resources/. A child launched with -m has no inherited
// sys.path, so it must find both packages without enabling site or the CWD.
fn standalone_windows_resources(repo: &Path) -> bool {
    cfg!(target_os = "windows")
        && repo.file_name().and_then(OsStr::to_str) == Some("resources")
        && repo.join("python313._pth").is_file()
        && repo.join("python313.zip").is_file()
}

fn resolve_python_binary(repo: &Path) -> PathBuf {
    #[cfg(target_os = "windows")]
    if standalone_windows_resources(repo) {
        // Fail closed on an incomplete install. Do not fall back to a Python
        // interpreter found on the user's PATH.
        return repo.join("pythonw.exe");
    }
    #[cfg(target_os = "windows")]
    let candidates: Vec<PathBuf> = vec![
        repo.join(".venv").join("Scripts").join("pythonw.exe"),
        repo.join(".saber-venv").join("Scripts").join("pythonw.exe"),
        repo.join(".mcp-venv").join("Scripts").join("pythonw.exe"),
        repo.join("python").join("pythonw.exe"),
        repo.join(".venv").join("Scripts").join("python.exe"),
        repo.join(".saber-venv").join("Scripts").join("python.exe"),
        repo.join(".mcp-venv").join("Scripts").join("python.exe"),
        repo.join("python").join("python.exe"),
    ];

    #[cfg(target_os = "macos")]
    let candidates: Vec<PathBuf> = {
        let home = std::env::var("HOME").ok();
        macos_python_candidates(repo, home.as_deref())
    };

    #[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
    let candidates: Vec<PathBuf> = vec![
        repo.join(".venv").join("bin").join("python"),
        repo.join(".mcp-venv").join("bin").join("python"),
        repo.join(".saber-venv").join("bin").join("python"),
    ];

    for candidate in candidates {
        if candidate.is_file() {
            return candidate;
        }
    }

    #[cfg(target_os = "windows")]
    {
        PathBuf::from("python")
    }
    #[cfg(not(target_os = "windows"))]
    {
        PathBuf::from("python3")
    }
}

pub fn is_managed_windows_install_dir(repo: &Path) -> bool {
    if repo.file_name() == Some(OsStr::new("resources"))
        || repo
            .file_name()
            .and_then(|name| name.to_str())
            .map(|name| name.eq_ignore_ascii_case("resources"))
            .unwrap_or(false)
    {
        return true;
    }
    let repo_lower = repo.to_string_lossy().to_ascii_lowercase();
    repo_lower.contains("\\program files\\") || repo_lower.contains("\\program files (x86)\\")
}

pub fn is_macos_app_translocation_dir(repo: &Path) -> bool {
    repo.to_string_lossy()
        .replace('\\', "/")
        .to_ascii_lowercase()
        .contains("/apptranslocation/")
}

pub fn is_managed_macos_bundle_dir(repo: &Path) -> bool {
    if is_macos_app_translocation_dir(repo) {
        return true;
    }
    let normalized = repo.to_string_lossy().replace('\\', "/");
    let lower = normalized.to_ascii_lowercase();
    lower.contains(".app/contents/resources")
        || lower.starts_with("/applications/")
        || lower == "/applications"
}

#[allow(dead_code)]
fn resolve_macos_managed_state_dir_for_home(repo: &Path, home: Option<&str>) -> Option<PathBuf> {
    if !is_managed_macos_bundle_dir(repo) {
        return None;
    }
    let home_dir = home.map(str::trim).filter(|s| !s.is_empty())?;
    Some(
        PathBuf::from(home_dir)
            .join("Library")
            .join("Application Support")
            .join("Avalon")
            .join(".relay"),
    )
}

#[cfg(target_os = "macos")]
fn ensure_macos_private_state_dir(dir: &Path) {
    if is_symlink_path(dir) {
        return;
    }
    if let Some(parent) = dir.parent() {
        if is_symlink_path(parent) {
            return;
        }
        let _ = fs::create_dir_all(parent);
    }
    if fs::create_dir_all(dir).is_ok() {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(dir, fs::Permissions::from_mode(0o700));
        }
    }
}

// ADR-05: Keep %LOCALAPPDATA%\Avalon\.relay default path intact for zero-breakage upgrades.
// On macOS managed .app bundles, redirect to $HOME/Library/Application Support/Avalon/.relay (0o700).
fn resolve_state_dir(repo: &Path) -> Option<PathBuf> {
    if let Ok(custom) = std::env::var("AVALON_STATE_DIR") {
        let trimmed = custom.trim();
        if !trimmed.is_empty() {
            return Some(PathBuf::from(trimmed));
        }
    }
    #[cfg(target_os = "windows")]
    {
        if is_managed_windows_install_dir(repo) {
            if let Ok(local_app_data) = std::env::var("LOCALAPPDATA") {
                let trimmed = local_app_data.trim();
                if !trimmed.is_empty() {
                    return Some(PathBuf::from(trimmed).join("Avalon").join(".relay"));
                }
            }
        }
    }
    #[cfg(target_os = "macos")]
    {
        let home = std::env::var("HOME").ok();
        if let Some(state_dir) = resolve_macos_managed_state_dir_for_home(repo, home.as_deref()) {
            ensure_macos_private_state_dir(&state_dir);
            return Some(state_dir);
        }
    }
    let _ = repo;
    None
}

fn resolve_saber_venv_python(repo: &Path) -> Option<PathBuf> {
    #[cfg(target_os = "windows")]
    let candidates: Vec<PathBuf> = vec![
        repo.join(".saber-venv").join("Scripts").join("pythonw.exe"),
        repo.join(".saber-venv").join("Scripts").join("python.exe"),
    ];
    #[cfg(target_os = "macos")]
    let candidates: Vec<PathBuf> = {
        let mut list = vec![
            repo.join(".saber-venv").join("bin").join("python3"),
            repo.join(".saber-venv").join("bin").join("python"),
        ];
        if let Ok(home) = std::env::var("HOME") {
            let trimmed = home.trim();
            if !trimmed.is_empty() {
                let user_saber = PathBuf::from(trimmed)
                    .join("Library")
                    .join("Application Support")
                    .join("Avalon")
                    .join(".saber-venv")
                    .join("bin");
                list.push(user_saber.join("python3"));
                list.push(user_saber.join("python"));
            }
        }
        list
    };
    #[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
    let candidates: Vec<PathBuf> = vec![
        repo.join(".saber-venv").join("bin").join("python3"),
        repo.join(".saber-venv").join("bin").join("python"),
    ];

    for candidate in candidates {
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

fn resolve_stderr_log_path(repo: &Path) -> PathBuf {
    let base_state = resolve_state_dir(repo).unwrap_or_else(|| repo.join(".relay"));
    base_state.join("logs").join("desktop-relay-stderr.log")
}

pub fn resolve_desktop_prefs_path(
    resource_dir: Option<&Path>,
    fallback_config_dir: Option<&Path>,
) -> Option<PathBuf> {
    if let Ok(custom) = std::env::var("AVALON_STATE_DIR") {
        let trimmed = custom.trim();
        if !trimmed.is_empty() {
            return Some(PathBuf::from(trimmed).join(DESKTOP_PREFS_FILENAME));
        }
    }
    if let Some(repo) = find_repo_root_with_resource(resource_dir) {
        let base_state = resolve_state_dir(&repo).unwrap_or_else(|| repo.join(".relay"));
        return Some(base_state.join(DESKTOP_PREFS_FILENAME));
    }
    #[cfg(target_os = "windows")]
    {
        if let Ok(local_app_data) = std::env::var("LOCALAPPDATA") {
            let trimmed = local_app_data.trim();
            if !trimmed.is_empty() {
                return Some(
                    PathBuf::from(trimmed)
                        .join("Avalon")
                        .join(".relay")
                        .join(DESKTOP_PREFS_FILENAME),
                );
            }
        }
    }
    #[cfg(target_os = "macos")]
    {
        if let Ok(home) = std::env::var("HOME") {
            let trimmed = home.trim();
            if !trimmed.is_empty() {
                let state_dir = PathBuf::from(trimmed)
                    .join("Library")
                    .join("Application Support")
                    .join("Avalon")
                    .join(".relay");
                ensure_macos_private_state_dir(&state_dir);
                return Some(state_dir.join(DESKTOP_PREFS_FILENAME));
            }
        }
    }
    fallback_config_dir.map(|dir| dir.join(DESKTOP_PREFS_FILENAME))
}

pub(crate) fn is_symlink_path(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .map(|meta| meta.file_type().is_symlink())
        .unwrap_or(false)
}

pub(crate) fn atomic_rename_with_retry(src: &Path, dst: &Path) -> std::io::Result<()> {
    let mut last_err = None;
    for attempt in 0..5 {
        match fs::rename(src, dst) {
            Ok(()) => return Ok(()),
            Err(err) if err.kind() == ErrorKind::PermissionDenied && attempt < 4 => {
                last_err = Some(err);
                std::thread::sleep(Duration::from_millis(25 * (attempt as u64 + 1)));
            }
            Err(err) => return Err(err),
        }
    }
    Err(last_err.unwrap_or_else(|| std::io::Error::new(ErrorKind::Other, "rename retry exhausted")))
}

pub fn load_desktop_prefs_from_path(path: &Path) -> DesktopPrefs {
    if is_symlink_path(path) {
        return DesktopPrefs::default();
    }
    if let Some(parent) = path.parent() {
        if is_symlink_path(parent) {
            return DesktopPrefs::default();
        }
    }
    let Ok(raw) = fs::read_to_string(path) else {
        return DesktopPrefs::default();
    };
    let mut prefs = serde_json::from_str::<DesktopPrefs>(&raw).unwrap_or_default();
    let has_explicit_schema = serde_json::from_str::<Value>(&raw)
        .ok()
        .and_then(|v| v.get("prefs_schema_version").and_then(|n| n.as_u64()))
        .unwrap_or(0)
        >= DESKTOP_PREFS_SCHEMA_VERSION as u64;
    if !has_explicit_schema {
        if !prefs.island_enabled && !prefs.close_to_tray && !prefs.auto_launch_island_on_minimize {
            prefs.close_to_tray = true;
            prefs.auto_launch_island_on_minimize = true;
        }
        prefs.prefs_schema_version = DESKTOP_PREFS_SCHEMA_VERSION;
    }
    if prefs.model_gateway_port == 0 {
        prefs.model_gateway_port = DEFAULT_MODEL_GATEWAY_PORT;
    }
    prefs.color_scheme = normalize_color_scheme(prefs.color_scheme.as_deref());
    prefs
}

pub fn save_desktop_prefs_to_path(path: &Path, prefs: &DesktopPrefs) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        if is_symlink_path(parent) {
            return Err("拒绝通过符号链接目录写入桌面偏好".to_string());
        }
        fs::create_dir_all(parent).map_err(|err| format!("创建桌面偏好目录失败：{err}"))?;
    }
    if is_symlink_path(path) {
        return Err("拒绝覆写符号链接目标 desktop-prefs.json".to_string());
    }
    let text = serde_json::to_string_pretty(prefs)
        .map_err(|err| format!("序列化桌面偏好失败：{err}"))?;
    let payload = format!("{text}\n");
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let seq = PREFS_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = path.with_file_name(format!(
        "desktop-prefs.{}.{}.{}.tmp",
        std::process::id(),
        stamp,
        seq
    ));
    if is_symlink_path(&tmp) {
        return Err("临时偏好文件路径为符号链接，已拒绝写入".to_string());
    }
    {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&tmp)
            .map_err(|err| format!("创建临时桌面偏好文件失败：{err}"))?;
        if let Err(err) = file.write_all(payload.as_bytes()) {
            drop(file);
            let _ = fs::remove_file(&tmp);
            return Err(format!("写入临时桌面偏好文件失败：{err}"));
        }
        let _ = file.sync_all();
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600));
    }
    if is_symlink_path(path) {
        let _ = fs::remove_file(&tmp);
        return Err("目标路径在写入期间变为符号链接，已中止替换".to_string());
    }
    let mut rename_err: Option<std::io::Error> = None;
    for attempt in 0..5 {
        match fs::rename(&tmp, path) {
            Ok(()) => {
                rename_err = None;
                break;
            }
            Err(err) if err.kind() == ErrorKind::PermissionDenied && attempt < 4 => {
                rename_err = Some(err);
                std::thread::sleep(Duration::from_millis(25 * (attempt as u64 + 1)));
            }
            Err(err) => {
                rename_err = Some(err);
                break;
            }
        }
    }
    if let Some(err) = rename_err {
        let _ = fs::remove_file(&tmp);
        return Err(format!("原子替换 desktop-prefs.json 失败：{err}"));
    }
    Ok(())
}

fn now_epoch_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn open_stderr_log_stdio(log_path: &Path, banner: &str) -> Stdio {
    if let Some(parent) = log_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(meta) = fs::symlink_metadata(log_path) {
        if meta.file_type().is_symlink() {
            return Stdio::null();
        }
        if meta.len() >= STDERR_LOG_MAX_BYTES {
            let rotated = log_path.with_extension("log.1");
            let _ = fs::remove_file(&rotated);
            let _ = fs::rename(log_path, &rotated);
        }
    }
    match OpenOptions::new().create(true).append(true).open(log_path) {
        Ok(mut file) => {
            let _ = writeln!(file, "\n[avalon-desktop] ts={} {banner}", now_epoch_secs());
            Stdio::from(file)
        }
        Err(_) => Stdio::null(),
    }
}

fn append_supervisor_log(log_path: &Path, line: &str) {
    if let Ok(meta) = fs::symlink_metadata(log_path) {
        if meta.file_type().is_symlink() {
            return;
        }
    }
    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(log_path) {
        let _ = writeln!(file, "[avalon-desktop] ts={} {line}", now_epoch_secs());
    }
}

fn read_stderr_tail_summary(log_path: &Path) -> Option<String> {
    let text = fs::read_to_string(log_path).ok()?;
    let tail: Vec<&str> = text
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty() && !line.starts_with("[avalon-desktop]"))
        .rev()
        .take(3)
        .collect();
    if tail.is_empty() {
        return None;
    }
    let joined: String = tail.into_iter().rev().collect::<Vec<_>>().join(" | ");
    let clipped: String = joined.chars().take(240).collect();
    Some(clipped)
}

#[cfg(target_os = "windows")]
fn system32_taskkill_path() -> PathBuf {
    let sys_root = std::env::var("SystemRoot")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "C:\\Windows".to_string());
    PathBuf::from(sys_root).join("System32").join("taskkill.exe")
}

fn terminate_managed_relay(mut managed: ManagedRelay) {
    if let Ok(Some(_)) = managed.child.try_wait() {
        return;
    }

    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let taskkill = system32_taskkill_path();
        let pid_str = managed.child.id().to_string();

        // Step 1: Attempt graceful tree shutdown without /F so SQLite & workers flush cleanly.
        let _ = Command::new(&taskkill)
            .args(["/PID", &pid_str, "/T"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .status();

        let deadline = Instant::now() + Duration::from_millis(GRACEFUL_STOP_TIMEOUT_MS);
        while Instant::now() < deadline {
            if let Ok(Some(_)) = managed.child.try_wait() {
                return;
            }
            std::thread::sleep(Duration::from_millis(100));
        }

        // Step 2: Escalate via Job Object termination + taskkill /T /F fallback.
        if let Some(ref job) = managed.job {
            job.terminate(0);
        }
        let _ = Command::new(&taskkill)
            .args(["/PID", &pid_str, "/T", "/F"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .status();
        let _ = managed.child.kill();
        let _ = managed.child.wait();
    }

    #[cfg(unix)]
    {
        extern "C" {
            fn kill(pid: i32, sig: i32) -> i32;
        }
        const SIGTERM: i32 = 15;
        const SIGKILL: i32 = 9;
        // Send SIGTERM to the entire process group (-pgid) first so desk.service cleanly stops its child tree.
        if let Ok(pid) = i32::try_from(managed.child.id()) {
            if pid > 0 {
                let pgid_neg = -pid;
                // SAFETY: POSIX kill(-pgid, SIGTERM) signals the child process group created via process_group(0).
                let pg_rc = unsafe { kill(pgid_neg, SIGTERM) };
                if pg_rc != 0 {
                    // Fallback to signaling the direct child PID when not a process group leader.
                    let _ = unsafe { kill(pid, SIGTERM) };
                }
                let deadline = Instant::now() + Duration::from_millis(GRACEFUL_STOP_TIMEOUT_MS);
                while Instant::now() < deadline {
                    if let Ok(Some(_)) = managed.child.try_wait() {
                        return;
                    }
                    std::thread::sleep(Duration::from_millis(100));
                }
                // Escalate to SIGKILL on the process group to prevent orphan workers from holding the port.
                let _ = unsafe { kill(pgid_neg, SIGKILL) };
            }
        }
        let _ = managed.child.kill();
        let _ = managed.child.wait();
    }

    #[cfg(all(not(target_os = "windows"), not(unix)))]
    {
        let _ = managed.child.kill();
        let _ = managed.child.wait();
    }
}

pub fn stop_spawned_relay() {
    let taken = if let Ok(mut guard) = supervisor_slot().lock() {
        guard.shutting_down = true;
        guard.generation = guard.generation.wrapping_add(1);
        guard.managed.take()
    } else {
        None
    };

    if let Some(managed) = taken {
        terminate_managed_relay(managed);
    }
}

pub fn resolve_service_entry_script(repo: &Path) -> PathBuf {
    repo.join("desktop").join("relay_service_entry.py")
}

fn is_safe_gateway_config_env(repo: &Path, raw: &str) -> bool {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return false;
    }
    let candidate = PathBuf::from(trimmed);
    if is_symlink_path(&candidate) {
        return false;
    }
    let Some(state_dir) = resolve_state_dir(repo) else {
        return false;
    };
    let profiles_dir = state_dir.join("model-profiles");
    let Ok(canon_profiles) = fs::canonicalize(&profiles_dir) else {
        return false;
    };
    let Ok(canon_cfg) = fs::canonicalize(&candidate) else {
        return false;
    };
    canon_cfg.starts_with(&canon_profiles)
}

fn apply_isolated_python_env(cmd: &mut Command, repo: &Path) {
    cmd.env_remove("PYTHONPATH")
        .env_remove("PYTHONSTARTUP")
        .env_remove("PYTHONINSPECT")
        .env_remove("PYTHONHOME")
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .env("AVALON_DISABLE_EXTERNAL_PLUGINS", "1");
    if let Ok(gw_cfg) = std::env::var("AVALON_MODEL_GATEWAY_CONFIG") {
        if !is_safe_gateway_config_env(repo, &gw_cfg) {
            cmd.env_remove("AVALON_MODEL_GATEWAY_CONFIG");
        }
    }
}

pub fn resolve_model_gateway_config_path(repo: &Path) -> Option<PathBuf> {
    if let Ok(custom) = std::env::var("AVALON_MODEL_GATEWAY_CONFIG") {
        let trimmed = custom.trim();
        if is_safe_gateway_config_env(repo, trimmed) {
            let path = PathBuf::from(trimmed);
            if !is_symlink_path(&path) && path.is_file() {
                return Some(path);
            }
        }
    }
    let base_state = resolve_state_dir(repo).unwrap_or_else(|| repo.join(".relay"));
    let candidate = base_state.join("model-profiles").join("gateway.json");
    if !is_symlink_path(&candidate) && candidate.is_file() {
        return Some(candidate);
    }
    None
}

pub fn resolve_model_gateway_port(
    preferred_port: u16,
    relay_port: u16,
    peer_port: Option<u16>,
    saber_port: Option<u16>,
) -> u16 {
    let mut candidate = if preferred_port > 0 {
        preferred_port
    } else {
        DEFAULT_MODEL_GATEWAY_PORT
    };
    for _ in 0..16 {
        let collides = candidate == relay_port
            || candidate == DEFAULT_MCP_PORT
            || peer_port == Some(candidate)
            || saber_port == Some(candidate);
        if !collides {
            return candidate;
        }
        candidate = if candidate < u16::MAX {
            candidate + 1
        } else {
            DEFAULT_MODEL_GATEWAY_PORT
        };
    }
    DEFAULT_MODEL_GATEWAY_PORT
}

fn build_service_args_with_prefs(
    repo: &Path,
    subcommand: &str,
    port: u16,
    prefs: &DesktopPrefs,
) -> Vec<String> {
    // Launch desk.service in Python isolated mode (-I) via validated desktop/relay_service_entry.py
    // so CWD / PYTHONPATH injection is impossible while `desk` resolves cleanly.
    let entry_script = resolve_service_entry_script(repo);
    let mut args = vec![
        "-I".to_string(),
        "-X".to_string(),
        "utf8".to_string(),
        entry_script.to_string_lossy().into_owned(),
        subcommand.to_string(),
        "--port".to_string(),
        port.to_string(),
        "--mcp-http-port".to_string(),
        DEFAULT_MCP_PORT.to_string(),
        "--auto-discover-agents".to_string(),
    ];
    let local_only = standalone_windows_resources(repo)
        && !matches!(
            std::env::var("AVALON_ENABLE_LAN_PEER").as_deref(),
            Ok("1")
        );
    let resolved_peer_port = if local_only || lan_peer_disabled() {
        args.push("--no-lan-peer".to_string());
        None
    } else {
        let peer_port = initial_peer_port(port);
        args.push("--peer-port".to_string());
        args.push(peer_port.to_string());
        Some(peer_port)
    };
    if let Some(state_dir) = resolve_state_dir(repo) {
        args.push("--state".to_string());
        args.push(state_dir.to_string_lossy().into_owned());
    }
    let resolved_saber_port = if !saber_disabled() {
        let saber_port = initial_saber_port(port, resolved_peer_port);
        args.push("--saber".to_string());
        args.push("--saber-port".to_string());
        args.push(saber_port.to_string());
        if let Some(saber_py) = resolve_saber_venv_python(repo) {
            args.push("--saber-python".to_string());
            args.push(saber_py.to_string_lossy().into_owned());
        }
        Some(saber_port)
    } else {
        None
    };
    if prefs.auto_start_model_gateway {
        if let Some(gw_cfg) = resolve_model_gateway_config_path(repo) {
            let gw_port = resolve_model_gateway_port(
                prefs.model_gateway_port,
                port,
                resolved_peer_port,
                resolved_saber_port,
            );
            args.push("--model-gateway-config".to_string());
            args.push(gw_cfg.to_string_lossy().into_owned());
            args.push("--model-gateway-port".to_string());
            args.push(gw_port.to_string());
        }
    }
    args
}

fn build_service_args(repo: &Path, subcommand: &str, port: u16) -> Vec<String> {
    let base_state = resolve_state_dir(repo).unwrap_or_else(|| repo.join(".relay"));
    let prefs = load_desktop_prefs_from_path(&base_state.join(DESKTOP_PREFS_FILENAME));
    build_service_args_with_prefs(repo, subcommand, port, &prefs)
}

fn spawn_managed_relay_child(repo: &Path, port: u16, reason: &str) -> Result<ManagedRelay, String> {
    let python = resolve_python_binary(repo);
    let args = build_service_args(repo, "run", port);
    let log_path = resolve_stderr_log_path(repo);
    let stderr_stdio = open_stderr_log_stdio(
        &log_path,
        &format!("spawn desk.service ({reason}) port={port} python={}", python.display()),
    );

    let mut cmd = Command::new(&python);
    cmd.current_dir(repo);
    apply_isolated_python_env(&mut cmd, repo);
    cmd.args(&args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(stderr_stdio);

    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    #[cfg(target_os = "macos")]
    {
        let augmented_path = build_macos_augmented_path(
            std::env::var("PATH").ok().as_deref(),
            std::env::var("HOME").ok().as_deref(),
        );
        cmd.env("PATH", augmented_path);
    }

    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }

    let child = cmd
        .spawn()
        .map_err(|err| format!("启动本机 Avalon 节点服务失败：{err}"))?;

    #[cfg(target_os = "windows")]
    let job = match win_job::WinJobObject::new_kill_on_close() {
        Ok(job_obj) => {
            if let Err(err) = job_obj.assign_child(&child) {
                append_supervisor_log(&log_path, &format!("warn: {err}"));
                None
            } else {
                Some(job_obj)
            }
        }
        Err(err) => {
            append_supervisor_log(&log_path, &format!("warn: {err}"));
            None
        }
    };

    Ok(ManagedRelay {
        child,
        #[cfg(target_os = "windows")]
        job,
        started_at: Instant::now(),
        stderr_log: Some(log_path),
    })
}

fn spawn_relay_watchdog(generation: u64, repo: PathBuf, port: u16) {
    let _ = std::thread::Builder::new()
        .name("avalon-relay-watchdog".to_string())
        .spawn(move || loop {
            std::thread::sleep(Duration::from_millis(1500));

            let crashed_info: Option<(String, Option<PathBuf>, u32)> = {
                let Ok(mut guard) = supervisor_slot().lock() else {
                    return;
                };
                if guard.shutting_down || guard.generation != generation {
                    return;
                }
                let Some(ref mut managed) = guard.managed else {
                    return;
                };
                match managed.child.try_wait() {
                    Ok(Some(status)) => {
                        let uptime_secs = managed.started_at.elapsed().as_secs();
                        let log_path = managed.stderr_log.clone();
                        guard.managed = None;
                        if uptime_secs >= STABLE_UPTIME_RESET_SECS {
                            guard.restart_attempts = 0;
                        }
                        let attempt = guard.restart_attempts + 1;
                        Some((format!("{status}"), log_path, attempt))
                    }
                    Ok(None) => {
                        if managed.started_at.elapsed().as_secs() >= STABLE_UPTIME_RESET_SECS {
                            guard.restart_attempts = 0;
                        }
                        None
                    }
                    Err(_) => None,
                }
            };

            let Some((status_desc, log_path, attempt)) = crashed_info else {
                continue;
            };

            if let Some(ref lp) = log_path {
                append_supervisor_log(
                    lp,
                    &format!(
                        "desk.service exited unexpectedly ({status_desc}); recovery attempt {attempt}/{MAX_AUTO_RESTARTS}"
                    ),
                );
            }

            if attempt > MAX_AUTO_RESTARTS {
                if let Some(ref lp) = log_path {
                    append_supervisor_log(
                        lp,
                        "max auto-restart attempts reached; stopping desktop watchdog",
                    );
                }
                return;
            }

            // Exponential backoff: 2s, 4s, 8s, 16s (interruptible every 200ms).
            let backoff_ms = 2000u64.saturating_mul(1u64 << (attempt - 1).min(4));
            let wait_deadline = Instant::now() + Duration::from_millis(backoff_ms);
            while Instant::now() < wait_deadline {
                std::thread::sleep(Duration::from_millis(200));
                if let Ok(guard) = supervisor_slot().lock() {
                    if guard.shutting_down || guard.generation != generation {
                        return;
                    }
                }
            }

            // If another valid Avalon relay is already serving this port, do not double-spawn.
            if probe_relay(port).ok {
                return;
            }

            match spawn_managed_relay_child(&repo, port, &format!("auto-recover #{attempt}")) {
                Ok(new_managed) => {
                    let Ok(mut guard) = supervisor_slot().lock() else {
                        terminate_managed_relay(new_managed);
                        return;
                    };
                    if guard.shutting_down || guard.generation != generation {
                        drop(guard);
                        terminate_managed_relay(new_managed);
                        return;
                    }
                    guard.restart_attempts = attempt;
                    guard.managed = Some(new_managed);
                }
                Err(err) => {
                    if let Some(ref lp) = log_path {
                        append_supervisor_log(lp, &format!("auto-recover #{attempt} failed: {err}"));
                    }
                    if let Ok(mut guard) = supervisor_slot().lock() {
                        if guard.generation == generation {
                            guard.restart_attempts = attempt;
                        }
                    }
                }
            }
        });
}

#[cfg(target_os = "windows")]
pub fn ensure_windows_autostart_with_resource(
    port: u16,
    resource_dir: Option<&Path>,
) -> Result<(), String> {
    if std::env::var("AVALON_DISABLE_WINDOWS_AUTOSTART")
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false)
    {
        return Ok(());
    }
    let Some(repo) = find_repo_root_with_resource(resource_dir) else {
        return Err("未定位 Avalon 根目录，无法注册开机计划任务".to_string());
    };
    // Neither extracting the portable ZIP nor starting the per-user desktop
    // should leave a scheduled task behind on this computer.
    if standalone_windows_resources(&repo) {
        return Ok(());
    }
    let python = resolve_python_binary(&repo);
    let args = build_service_args(&repo, "install-windows", port);
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let mut cmd = Command::new(&python);
    cmd.current_dir(&repo);
    apply_isolated_python_env(&mut cmd, &repo);
    let status = cmd
        .args(&args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW)
        .status()
        .map_err(|err| format!("注册 Windows 开机自启任务失败：{err}"))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!("Windows 计划任务注册返回状态码 {:?}", status.code()))
    }
}

#[cfg(not(target_os = "windows"))]
pub fn ensure_windows_autostart_with_resource(
    _port: u16,
    _resource_dir: Option<&Path>,
) -> Result<(), String> {
    Ok(())
}

#[allow(dead_code)]
pub fn ensure_windows_autostart(port: u16) -> Result<(), String> {
    ensure_windows_autostart_with_resource(port, None)
}

#[cfg(target_os = "macos")]
fn current_macos_uid() -> u32 {
    extern "C" {
        fn getuid() -> u32;
    }
    // SAFETY: POSIX getuid() always succeeds and has no side effects.
    unsafe { getuid() }
}

#[cfg(target_os = "macos")]
pub fn ensure_macos_autostart_with_resource(
    port: u16,
    resource_dir: Option<&Path>,
) -> Result<(), String> {
    if std::env::var("AVALON_DISABLE_MACOS_AUTOSTART")
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false)
    {
        return Ok(());
    }
    let Some(repo) = find_repo_root_with_resource(resource_dir) else {
        return Err("未定位 Avalon 根目录，无法注册 macOS LaunchAgent".to_string());
    };
    if is_macos_app_translocation_dir(&repo) {
        return Ok(());
    }
    let python = resolve_python_binary(&repo);
    let args = build_service_args(&repo, "install-macos", port);
    let augmented_path = build_macos_augmented_path(
        std::env::var("PATH").ok().as_deref(),
        std::env::var("HOME").ok().as_deref(),
    );
    let mut cmd = Command::new(&python);
    apply_isolated_python_env(&mut cmd, &repo);
    let status = cmd.current_dir(&repo)
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .env("PATH", augmented_path)
        .args(&args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map_err(|err| format!("注册 macOS LaunchAgent 自启服务失败：{err}"))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!(
            "macOS LaunchAgent 注册返回状态码 {:?}",
            status.code()
        ))
    }
}

#[cfg(not(target_os = "macos"))]
pub fn ensure_macos_autostart_with_resource(
    _port: u16,
    _resource_dir: Option<&Path>,
) -> Result<(), String> {
    Ok(())
}

pub fn start_local_relay_service_with_resource(
    port: u16,
    resource_dir: Option<&Path>,
) -> Result<StartRelayResult, String> {
    let _start_guard = start_mutex()
        .lock()
        .map_err(|_| "中继启动锁异常".to_string())?;

    let current = probe_relay(port);
    if current.ok {
        return Ok(StartRelayResult {
            started: true,
            method: "already-running".to_string(),
            port,
            message: current.message,
        });
    }

    #[cfg(target_os = "macos")]
    if port == DEFAULT_RELAY_PORT {
        let uid = current_macos_uid();
        let target = format!("gui/{uid}/org.avalon.relaydesk");
        if let Ok(status) = Command::new("/bin/launchctl")
            .args(["kickstart", &target])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
        {
            if status.success() {
                return Ok(StartRelayResult {
                    started: true,
                    method: "launchd-agent".to_string(),
                    port,
                    message: "已通过 macOS launchctl kickstart 启动 org.avalon.relaydesk，正在等待就绪…".to_string(),
                });
            }
        }
    }

    #[cfg(target_os = "linux")]
    if port == DEFAULT_RELAY_PORT {
        if let Ok(status) = Command::new("systemctl")
            .args(["--user", "start", "relaydesk.service"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
        {
            if status.success() {
                return Ok(StartRelayResult {
                    started: true,
                    method: "systemd-user".to_string(),
                    port,
                    message: "已通过 systemd --user 启动 relaydesk.service，正在等待就绪…".to_string(),
                });
            }
        }
    }

    let Some(repo) = find_repo_root_with_resource(resource_dir) else {
        return Err(
            "未自动定位 Avalon 工程目录。请设置 AVALON_HOME 环境变量，或在终端执行 launchctl kickstart gui/$(id -u)/org.avalon.relaydesk / systemctl --user start relaydesk.service / python3 -m desk.service run。".to_string()
        );
    };

    // Cleanly stop any previously managed child before spawning a replacement.
    let previous = if let Ok(mut guard) = supervisor_slot().lock() {
        guard.generation = guard.generation.wrapping_add(1);
        guard.managed.take()
    } else {
        None
    };
    if let Some(prev) = previous {
        terminate_managed_relay(prev);
    }

    let mut managed = spawn_managed_relay_child(&repo, port, "manual-start")?;

    // Short early-crash check so immediate Python import/config failures are reported clearly.
    std::thread::sleep(Duration::from_millis(IMMEDIATE_CRASH_CHECK_MS));
    if let Ok(Some(status)) = managed.child.try_wait() {
        let detail = managed
            .stderr_log
            .as_deref()
            .and_then(read_stderr_tail_summary)
            .map(|s| format!("：{s}"))
            .unwrap_or_default();
        return Err(format!(
            "本机 Avalon 节点服务启动后立即退出（{status}）{detail}"
        ));
    }

    let generation = if let Ok(mut guard) = supervisor_slot().lock() {
        guard.shutting_down = false;
        guard.restart_attempts = 0;
        guard.generation = guard.generation.wrapping_add(1);
        let gen = guard.generation;
        guard.managed = Some(managed);
        gen
    } else {
        terminate_managed_relay(managed);
        return Err("中继托管状态锁异常".to_string());
    };

    spawn_relay_watchdog(generation, repo, port);

    Ok(StartRelayResult {
        started: true,
        method: "desk-service-subprocess".to_string(),
        port,
        message: format!("已拉起本机 Avalon 节点服务（127.0.0.1:{port} · Saber + 自动发现），正在等待就绪…"),
    })
}

#[allow(dead_code)]
pub fn start_local_relay_service(port: u16) -> Result<StartRelayResult, String> {
    start_local_relay_service_with_resource(port, None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::thread;

    #[cfg(target_os = "windows")]
    #[test]
    fn standalone_runtime_prefers_the_embedded_interpreter_and_skips_startup() {
        let root = std::env::temp_dir().join(format!("avalon-packaged-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let repo = root.join("resources");
        fs::create_dir(&repo).unwrap();
        assert!(!standalone_windows_resources(&repo));
        for file in ["python313._pth", "python313.zip"] {
            fs::write(repo.join(file), b"").unwrap();
        }
        assert!(standalone_windows_resources(&repo));
        assert_eq!(resolve_python_binary(&repo), repo.join("pythonw.exe"));
        fs::create_dir(repo.join("desk")).unwrap();
        fs::write(repo.join("desk/server.py"), b"").unwrap();
        assert!(ensure_windows_autostart_with_resource(8765, Some(&root)).is_ok());
        if std::env::var("AVALON_ENABLE_LAN_PEER").as_deref() != Ok("1") {
            let args = build_service_args(&repo, "run", 8765);
            assert!(args.iter().any(|a| a == "--no-lan-peer"));
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn port_validation_rejects_zero() {
        assert!(normalize_port(Some(0), 8765).is_err());
        assert_eq!(normalize_port(None, 8765).unwrap(), 8765);
        assert_eq!(normalize_port(Some(9001), 8765).unwrap(), 9001);
    }

    #[test]
    fn view_url_allowlists_known_views_including_team() {
        assert_eq!(
            relay_view_url(8765, Some("roundtable"), false),
            "http://127.0.0.1:8765/?view=roundtable"
        );
        assert_eq!(
            relay_view_url(8765, Some("team"), false),
            "http://127.0.0.1:8765/?view=grants"
        );
        assert_eq!(
            relay_view_url(8765, Some("allowances"), true),
            "http://127.0.0.1:8765/?view=allowances&compact=1"
        );
        assert_eq!(
            relay_view_url(8765, Some("javascript:alert(1)"), false),
            "http://127.0.0.1:8765/"
        );
        assert_eq!(
            relay_view_url(8765, None, true),
            "http://127.0.0.1:8765/?compact=1"
        );
        assert_eq!(relay_island_url(8765), "http://127.0.0.1:8765/?island=1");
        assert_eq!(relay_pet_url(8765), "http://127.0.0.1:8765/?pet=1");
    }

    #[test]
    fn minimize_to_island_policy_and_desktop_info() {
        assert!(should_auto_show_island_on_minimize(true, false, false));
        assert!(!should_auto_show_island_on_minimize(false, false, false));
        assert!(!should_auto_show_island_on_minimize(true, true, false));
        assert!(!should_auto_show_island_on_minimize(true, false, true));

        assert!(should_auto_hide_island_on_restore(true, false, false));
        assert!(!should_auto_hide_island_on_restore(true, true, false));
        assert!(!should_auto_hide_island_on_restore(false, false, false));
        assert!(!should_auto_hide_island_on_restore(true, false, true));

        let info = build_desktop_info(8765, false);
        assert_eq!(info.version, "3.5.4");
        assert!(!info.frameless);
        assert!(info.island_supported);
        assert!(info.pet_supported);
        assert!(!info.minimize_to_island);
        assert!(build_desktop_info(8765, true).minimize_to_island);

        assert_eq!(sanitize_island_dock(Some("left")), "left");
        assert_eq!(sanitize_island_dock(Some("RIGHT")), "right");
        assert_eq!(sanitize_island_dock(Some("bottom")), "top");
        assert_eq!(
            relay_island_url_with_dock(8765, "left"),
            "http://127.0.0.1:8765/?island=1&dock=left"
        );
        assert!(is_managed_windows_install_dir(Path::new("Avalon/resources")));
        assert!(is_managed_windows_install_dir(Path::new(
            "C:\\Program Files\\Avalon\\app"
        )));
        assert!(!is_managed_windows_install_dir(Path::new("Avalon/dev")));
    }

    #[test]
    fn parses_http_status_codes() {
        assert_eq!(parse_http_status_code("HTTP/1.1 200 OK\r\n"), Some(200));
        assert_eq!(
            parse_http_status_code("HTTP/1.0 401 Unauthorized\r\nContent-Type: application/json"),
            Some(401)
        );
        assert_eq!(parse_http_status_code("NOT_HTTP 200"), None);
    }

    #[test]
    fn peer_port_avoids_relay_port_collision_and_populates_service_args() {
        assert_eq!(initial_peer_port(8765), DEFAULT_PEER_PORT);
        assert_eq!(initial_peer_port(DEFAULT_PEER_PORT), DEFAULT_PEER_PORT + 1);
        assert_eq!(
            initial_saber_port(8765, Some(DEFAULT_PEER_PORT)),
            DEFAULT_SABER_PORT
        );
        assert_eq!(
            initial_saber_port(DEFAULT_SABER_PORT, Some(DEFAULT_PEER_PORT)),
            DEFAULT_SABER_PORT + 1
        );
        assert_eq!(
            initial_saber_port(8765, Some(DEFAULT_SABER_PORT)),
            DEFAULT_SABER_PORT + 1
        );
        let args = build_service_args(Path::new("."), "run", 8765);
        assert_eq!(args.first().map(String::as_str), Some("-I"));
        assert!(args.iter().any(|a| a.ends_with("relay_service_entry.py")));
        assert!(args.contains(&"--peer-port".to_string()));
        assert!(args.contains(&DEFAULT_PEER_PORT.to_string()));
        assert!(args.contains(&"--saber".to_string()));
        assert!(args.contains(&"--saber-port".to_string()));
        assert!(args.contains(&DEFAULT_SABER_PORT.to_string()));
    }

    #[test]
    fn find_repo_root_prefers_resource_dir_and_blocks_cwd_hijack_in_release_mode() {
        let base = std::env::temp_dir().join(format!(
            "avalon-root-test-{}-{}",
            std::process::id(),
            now_epoch_secs()
        ));
        let fake_cwd = base.join("untrusted-cwd");
        let real_res = base.join("packaged-resources");
        fs::create_dir_all(fake_cwd.join("desk")).unwrap();
        fs::create_dir_all(real_res.join("desk")).unwrap();
        fs::write(fake_cwd.join("desk").join("server.py"), "# hijack").unwrap();
        fs::write(real_res.join("desk").join("server.py"), "# packaged").unwrap();

        let packaged = find_repo_root_from_candidates(
            Some(&fake_cwd),
            Some(&real_res),
            None,
            Some(&fake_cwd),
            false,
        );
        assert_eq!(packaged.as_deref(), Some(real_res.as_path()));

        // Release mode with no resource_dir / exe_dir must NOT fall back to untrusted CWD.
        let blocked = find_repo_root_from_candidates(None, None, None, Some(&fake_cwd), false);
        assert_eq!(blocked, None);

        // Dev mode allows CWD fallback when resource_dir is absent.
        let dev_found = find_repo_root_from_candidates(None, None, None, Some(&fake_cwd), true);
        assert_eq!(dev_found.as_deref(), Some(fake_cwd.as_path()));

        #[cfg(not(debug_assertions))]
        assert!(!allow_dev_repo_fallback());

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn probes_mock_healthz_and_legacy_api_me_and_rejects_404() {
        // 1. /healthz 200 with Avalon JSON passes in a single request
        let listener_hz = TcpListener::bind("127.0.0.1:0").unwrap();
        let port_hz = listener_hz.local_addr().unwrap().port();
        let h1 = thread::spawn(move || {
            if let Ok((mut conn, _)) = listener_hz.accept() {
                let mut req = [0u8; 512];
                let _ = conn.read(&mut req);
                let _ = conn.write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 43\r\n\r\n{\"ok\":true,\"service\":\"avalon-relaydesk\"}   ",
                );
            }
        });
        let hz = probe_relay(port_hz);
        h1.join().unwrap();
        assert!(hz.ok);
        assert_eq!(hz.status_code, Some(200));
        assert_eq!(hz.state, "online");

        // 2. Legacy server: /healthz -> 404, /api/me -> 401 JSON -> auth_required
        let listener_me = TcpListener::bind("127.0.0.1:0").unwrap();
        let port_me = listener_me.local_addr().unwrap().port();
        let h2 = thread::spawn(move || {
            for idx in 0..2 {
                if let Ok((mut conn, _)) = listener_me.accept() {
                    let mut req = [0u8; 512];
                    let _ = conn.read(&mut req);
                    if idx == 0 {
                        let _ = conn.write_all(
                            b"HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\nContent-Length: 19\r\n\r\n{\"error\":\"missing\"}",
                        );
                    } else {
                        let _ = conn.write_all(
                            b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: 17\r\n\r\n{\"error\":\"login\"}",
                        );
                    }
                }
            }
        });
        let me = probe_relay(port_me);
        h2.join().unwrap();
        assert!(me.ok);
        assert!(me.reachable);
        assert!(!me.authenticated);
        assert_eq!(me.status_code, Some(401));
        assert_eq!(me.state, "auth_required");

        // 3. Foreign server returning 404 on both endpoints MUST NOT be treated as alive
        let listener_404 = TcpListener::bind("127.0.0.1:0").unwrap();
        let port_404 = listener_404.local_addr().unwrap().port();
        let h3 = thread::spawn(move || {
            for _ in 0..2 {
                if let Ok((mut conn, _)) = listener_404.accept() {
                    let mut req = [0u8; 512];
                    let _ = conn.read(&mut req);
                    let _ = conn.write_all(
                        b"HTTP/1.1 404 Not Found\r\nContent-Type: text/html\r\nContent-Length: 9\r\n\r\nNot Found",
                    );
                }
            }
        });
        let foreign = probe_relay(port_404);
        h3.join().unwrap();
        assert!(!foreign.ok);
        assert!(foreign.reachable);
        assert_eq!(foreign.status_code, Some(404));
        assert_eq!(foreign.state, "degraded");
    }

    #[test]
    fn desktop_prefs_defaults_patch_and_atomic_persistence() {
        let base = std::env::temp_dir().join(format!(
            "avalon-prefs-test-{}-{}",
            std::process::id(),
            now_epoch_secs()
        ));
        let prefs_path = base.join(DESKTOP_PREFS_FILENAME);

        // Missing file returns quiet main-window + close-to-floating-rail defaults
        let defaults = load_desktop_prefs_from_path(&prefs_path);
        assert!(!defaults.island_enabled);
        assert!(defaults.island_quiet_mode);
        assert!(defaults.close_to_tray);
        assert!(defaults.auto_launch_island_on_minimize);
        assert_eq!(defaults.prefs_schema_version, DESKTOP_PREFS_SCHEMA_VERSION);
        assert_eq!(defaults.color_scheme, None);

        // Partial patch and camelCase JSON aliases merge cleanly
        let patch: DesktopPrefsPatch = serde_json::from_str(
            r#"{"islandEnabled":true,"closeToTray":false,"colorScheme":"LIGHT"}"#,
        )
        .unwrap();
        let mut updated = defaults.clone();
        updated.apply_patch(&patch);
        assert!(updated.island_enabled);
        assert!(updated.island_quiet_mode);
        assert!(!updated.close_to_tray);
        assert!(updated.auto_launch_island_on_minimize);
        assert_eq!(updated.color_scheme.as_deref(), Some("light"));

        save_desktop_prefs_to_path(&prefs_path, &updated).unwrap();
        let reloaded = load_desktop_prefs_from_path(&prefs_path);
        assert_eq!(reloaded, updated);

        // Legacy v1 all-false config auto-migrates once to close-to-rail defaults
        fs::write(
            &prefs_path,
            r#"{"island_enabled":false,"island_quiet_mode":true,"close_to_tray":false,"auto_launch_island_on_minimize":false}"#,
        )
        .unwrap();
        let migrated = load_desktop_prefs_from_path(&prefs_path);
        assert!(!migrated.island_enabled);
        assert!(migrated.close_to_tray);
        assert!(migrated.auto_launch_island_on_minimize);
        assert_eq!(migrated.prefs_schema_version, DESKTOP_PREFS_SCHEMA_VERSION);

        // Corrupt JSON falls back to safe defaults
        fs::write(&prefs_path, "{corrupt}").unwrap();
        assert_eq!(
            load_desktop_prefs_from_path(&prefs_path),
            DesktopPrefs::default()
        );

        // Partial JSON keeps default true for island_quiet_mode via serde(default)
        fs::write(&prefs_path, r#"{"close_to_tray":true}"#).unwrap();
        let partial = load_desktop_prefs_from_path(&prefs_path);
        assert!(!partial.island_enabled);
        assert!(partial.island_quiet_mode);
        assert!(partial.close_to_tray);

        #[cfg(unix)]
        {
            let real_target = base.join("real-target.json");
            fs::write(&real_target, r#"{"island_enabled":true}"#).unwrap();
            let sym_path = base.join("sym-desktop-prefs.json");
            std::os::unix::fs::symlink(&real_target, &sym_path).unwrap();
            assert_eq!(
                load_desktop_prefs_from_path(&sym_path),
                DesktopPrefs::default()
            );
            assert!(save_desktop_prefs_to_path(&sym_path, &updated).is_err());
        }

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn island_ready_handshake_and_fallback_guardrails() {
        assert!(!should_reveal_island_on_ready(false, false, false));
        assert!(should_reveal_island_on_ready(true, false, false));
        assert!(should_reveal_island_on_ready(false, true, false));
        assert!(!should_reveal_island_on_ready(true, true, true));

        assert!(should_reveal_island_on_fallback(
            true, true, true, false, false
        ));
        assert!(!should_reveal_island_on_fallback(
            false, true, true, false, false
        ));
        assert!(!should_reveal_island_on_fallback(
            true, false, true, false, false
        ));
        assert!(!should_reveal_island_on_fallback(
            true, true, false, false, false
        ));
        assert!(!should_reveal_island_on_fallback(
            true, true, true, true, false
        ));
        assert!(!should_reveal_island_on_fallback(
            true, true, true, false, true
        ));
    }

    #[test]
    fn single_instance_argv_view_parsing_enforces_allowlist() {
        let argv_eq = vec!["avalon.exe".to_string(), "--view=gateway".to_string()];
        assert_eq!(parse_single_instance_view(&argv_eq), Some("gateway"));
        for view in ["library", "artifacts", "extensions", "grants", "connections"] {
            let args = vec!["avalon.exe".to_string(), format!("--view={view}")];
            assert_eq!(parse_single_instance_view(&args), Some(view));
            let args = vec!["avalon.exe".to_string(), "--view".into(), view.to_uppercase()];
            assert_eq!(parse_single_instance_view(&args), Some(view));
        }
        let team = vec!["avalon.exe".to_string(), "--view=TEAM".into()];
        assert_eq!(parse_single_instance_view(&team), Some("grants"));

        let argv_split = vec![
            "avalon.exe".to_string(),
            "--foo".to_string(),
            "--view".to_string(),
            "RoundTable".to_string(),
        ];
        assert_eq!(parse_single_instance_view(&argv_split), Some("roundtable"));

        let argv_upper = vec!["avalon.exe".to_string(), "--VIEW=Allowances".to_string()];
        assert_eq!(parse_single_instance_view(&argv_upper), Some("allowances"));

        let argv_bad = vec![
            "avalon.exe".to_string(),
            "--view=javascript:alert(1)".to_string(),
        ];
        assert_eq!(parse_single_instance_view(&argv_bad), None);

        let argv_empty = vec!["avalon.exe".to_string()];
        assert_eq!(parse_single_instance_view(&argv_empty), None);
    }

    #[test]
    fn model_gateway_prefs_backward_compat_and_service_args() {
        let base = std::env::temp_dir().join(format!(
            "avalon-gw-prefs-test-{}-{}",
            std::process::id(),
            now_epoch_secs()
        ));
        let prefs_path = base.join(".relay").join(DESKTOP_PREFS_FILENAME);
        fs::create_dir_all(prefs_path.parent().unwrap()).unwrap();

        // Legacy desktop-prefs.json without gateway fields deserializes cleanly with defaults
        fs::write(
            &prefs_path,
            r#"{"island_enabled":false,"island_quiet_mode":true,"close_to_tray":true,"auto_launch_island_on_minimize":true,"prefs_schema_version":2}"#,
        )
        .unwrap();
        let loaded = load_desktop_prefs_from_path(&prefs_path);
        assert!(!loaded.auto_start_model_gateway);
        assert_eq!(loaded.model_gateway_port, DEFAULT_MODEL_GATEWAY_PORT);

        // Patch supports camelCase aliases and rejects port 0
        let patch: DesktopPrefsPatch = serde_json::from_str(
            r#"{"autoStartModelGateway":true,"modelGatewayPort":8772}"#,
        )
        .unwrap();
        let mut enabled_prefs = loaded.clone();
        enabled_prefs.apply_patch(&patch);
        assert!(enabled_prefs.auto_start_model_gateway);
        assert_eq!(enabled_prefs.model_gateway_port, 8772);

        let zero_port_patch: DesktopPrefsPatch =
            serde_json::from_str(r#"{"model_gateway_port":0}"#).unwrap();
        enabled_prefs.apply_patch(&zero_port_patch);
        assert_eq!(enabled_prefs.model_gateway_port, 8772);

        // Without gateway.json, --model-gateway-config is omitted even when auto_start is true
        let args_missing = build_service_args_with_prefs(&base, "run", 8765, &enabled_prefs);
        assert!(!args_missing.contains(&"--model-gateway-config".to_string()));

        // With gateway.json present, --model-gateway-config and --model-gateway-port are passed
        let gw_cfg = base
            .join(".relay")
            .join("model-profiles")
            .join("gateway.json");
        fs::create_dir_all(gw_cfg.parent().unwrap()).unwrap();
        fs::write(&gw_cfg, "{}\n").unwrap();

        let args_off = build_service_args_with_prefs(&base, "run", 8765, &loaded);
        assert!(!args_off.contains(&"--model-gateway-config".to_string()));

        let args_on = build_service_args_with_prefs(&base, "run", 8765, &enabled_prefs);
        assert!(args_on.contains(&"--model-gateway-config".to_string()));
        assert!(args_on.contains(&gw_cfg.to_string_lossy().into_owned()));
        assert!(args_on.contains(&"--model-gateway-port".to_string()));
        assert!(args_on.contains(&"8772".to_string()));

        // Port collision avoidance
        assert_eq!(
            resolve_model_gateway_port(8765, 8765, Some(8768), Some(8779)),
            8766
        );
        assert_eq!(
            resolve_model_gateway_port(0, 8765, Some(8768), Some(8779)),
            DEFAULT_MODEL_GATEWAY_PORT
        );

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn macos_bundle_state_dir_python_priority_path_and_resources_root() {
        assert!(is_managed_macos_bundle_dir(Path::new(
            "/Applications/Avalon.app/Contents/Resources"
        )));
        assert!(is_managed_macos_bundle_dir(Path::new(
            "/Volumes/Avalon/Avalon.app/Contents/Resources"
        )));
        assert!(is_macos_app_translocation_dir(Path::new(
            "/private/var/folders/ab/cd/T/AppTranslocation/SAMPLE-ID/d/Avalon.app/Contents/Resources"
        )));
        assert!(!is_macos_app_translocation_dir(Path::new(
            "/Applications/Avalon.app/Contents/Resources"
        )));
        assert!(is_managed_macos_bundle_dir(Path::new(
            "/private/var/folders/ab/cd/T/AppTranslocation/SAMPLE-ID/d/Avalon.app/Contents/Resources"
        )));
        assert!(is_managed_macos_bundle_dir(Path::new(
            "/Applications/Avalon"
        )));
        assert!(!is_managed_macos_bundle_dir(Path::new(
            "/opt/avalon-dev/avalon-relaydesk"
        )));

        let home_stub = "/tmp/avalon-macos-home";
        let redirected = resolve_macos_managed_state_dir_for_home(
            Path::new("/Applications/Avalon.app/Contents/Resources"),
            Some(home_stub),
        )
        .unwrap();
        assert_eq!(
            redirected,
            PathBuf::from(home_stub)
                .join("Library")
                .join("Application Support")
                .join("Avalon")
                .join(".relay")
        );
        assert_eq!(
            resolve_macos_managed_state_dir_for_home(
                Path::new("/opt/avalon-dev/avalon-relaydesk"),
                Some(home_stub),
            ),
            None
        );

        let repo = Path::new("/Applications/Avalon.app/Contents/Resources");
        let py_candidates = macos_python_candidates(repo, Some(home_stub));
        assert_eq!(
            py_candidates[0],
            repo.join("python").join("bin").join("python3")
        );
        assert_eq!(
            py_candidates[1],
            PathBuf::from(home_stub)
                .join("Library")
                .join("Application Support")
                .join("Avalon")
                .join(".venv")
                .join("bin")
                .join("python3")
        );
        assert_eq!(
            py_candidates[2],
            repo.join(".venv").join("bin").join("python3")
        );
        let hb_pos = py_candidates
            .iter()
            .position(|p| p.as_path() == Path::new("/opt/homebrew/bin/python3"))
            .unwrap();
        let ul_pos = py_candidates
            .iter()
            .position(|p| p.as_path() == Path::new("/usr/local/bin/python3"))
            .unwrap();
        let fw_pos = py_candidates
            .iter()
            .position(|p| {
                p.as_path()
                    == Path::new("/Library/Frameworks/Python.framework/Versions/Current/bin/python3")
            })
            .unwrap();
        assert!(hb_pos > 2 && ul_pos > hb_pos && fw_pos > ul_pos);

        let aug = build_macos_augmented_path(Some("/usr/bin:/bin:/opt/homebrew/bin"), Some(home_stub));
        let parts: Vec<&str> = aug.split(':').collect();
        assert_eq!(parts[0], "/opt/homebrew/bin");
        assert!(parts.contains(&"/opt/homebrew/sbin"));
        assert!(parts.contains(&"/usr/local/bin"));
        assert!(parts.contains(&"/tmp/avalon-macos-home/.local/bin"));
        assert!(parts.contains(&"/tmp/avalon-macos-home/.cargo/bin"));
        assert!(parts.contains(&"/usr/bin"));
        assert_eq!(
            parts.iter().filter(|&&p| p == "/opt/homebrew/bin").count(),
            1
        );

        let base = std::env::temp_dir().join(format!(
            "avalon-macos-bundle-root-{}-{}",
            std::process::id(),
            now_epoch_secs()
        ));
        let macos_bin_dir = base.join("Avalon.app").join("Contents").join("MacOS");
        let resources_dir = base.join("Avalon.app").join("Contents").join("Resources");
        fs::create_dir_all(&macos_bin_dir).unwrap();
        fs::create_dir_all(resources_dir.join("desk")).unwrap();
        fs::write(resources_dir.join("desk").join("server.py"), "# bundle").unwrap();
        let found = find_repo_root_from_candidates(
            None,
            None,
            Some(&macos_bin_dir),
            None,
            false,
        );
        assert_eq!(found.as_deref(), Some(resources_dir.as_path()));
        let _ = fs::remove_dir_all(&base);
    }
}
