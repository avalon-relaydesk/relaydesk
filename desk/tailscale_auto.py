"""Tailscale B2 zero-Go automation, Funnel circuit breaker, dynamic trusted-host hot-reload, and peer discovery.

Design invariants (Phase 1B / Allen Decision 1):
- Zero Go dependencies: orchestrates the user-installed system `tailscale` CLI via read-only status checks
  and tailnet-private `tailscale serve` commands only.
- User installs Tailscale and approves the device manually during onboarding; Avalon automates detection,
  step-by-step Chinese setup guidance, private HTTPS proxying (`:443 -> relay`, `:8443 -> mcp`),
  `<state_dir>/runtime-network.json` persistence, hot-reloaded loopback Host trust, and Tailnet peer discovery.
- Physical Fail-Closed Funnel Circuit Breaker:
  1. Never invokes any CLI command containing `funnel`.
  2. Inspects `tailscale serve status --json` before and after applying Serve routes; if ANY `AllowFunnel`
     entry is truthy (top-level or nested under `Foreground`), immediately blocks proxying, returns
     `ok=False, funnel_blocked=True`, and refuses to write `runtime-network.json`.
- Anti-DNS-Rebinding:
  `is_trusted_loopback_proxy_host()` permits runtime-trusted FQDN matching ONLY when the TCP `client_ip`
  is a loopback IP (`127.0.0.1` / `::1` / `::ffff:127.0.0.1`) and `runtime-network.json` has explicit
  `allow_funnel is False` and a strictly validated lowercase FQDN.
- Anti-SSRF Peer Discovery:
  `discover_tailscale_avalon_peers()` probes ONLY `100.64.0.0/10` Tailscale CGNAT IPv4 addresses via
  bounded direct `http.client.HTTPConnection` `GET /peer/healthz` (zero HTTP redirects).
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
import http.client
import inspect
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from .fs_compat import atomic_write_text, windows_creationflags
from .store import Fault, timestamp

TAILSCALE_DOWNLOAD_URL = "https://tailscale.com/download"
TAILSCALE_ADMIN_MACHINES_URL = "https://login.tailscale.com/admin/machines"
RUNTIME_NETWORK_FILENAME = "runtime-network.json"

DEFAULT_RELAY_PORT = 8765
DEFAULT_MCP_PORT = 8775
DEFAULT_PEER_PORT = 8768
TAILSCALE_RELAY_HTTPS_PORT = 443
TAILSCALE_MCP_HTTPS_PORT = 8443

TAILSCALE_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")

_MAX_RUNTIME_NETWORK_BYTES = 64 * 1024
_MAX_HEALTHZ_BODY_BYTES = 32 * 1024
_MAX_DISCOVER_PEERS = 64
_MAX_TRUSTED_CACHE_ENTRIES = 64
_DEFAULT_CLI_TIMEOUT = 5.0

# Strict lowercase multi-label FQDN:
# - labels: 1..63 chars of [a-z0-9-], cannot start/end with '-'
# - at least 2 labels, TLD must start with [a-z] and be 2..63 chars (excludes IPv4 literals & localhost)
_VALID_FQDN_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"\.[a-z][a-z0-9-]{0,61}[a-z0-9]$"
)
_HOST_HEADER_FORBIDDEN_CHARS = frozenset("/\\@?*#,\t\r\n \x00")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_TRUSTED_HOSTS_CACHE_LOCK = threading.Lock()
_TRUSTED_HOSTS_CACHE: OrderedDict[str, tuple[tuple[int, int], frozenset[str]]] = OrderedDict()

_UNSET = object()


def _cache_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def clear_runtime_trusted_hosts_cache() -> None:
    """Clear the in-memory `(mtime_ns, size)` cache for `runtime-network.json`."""
    with _TRUSTED_HOSTS_CACHE_LOCK:
        _TRUSTED_HOSTS_CACHE.clear()


def _invalidate_trusted_host_cache(path: Path) -> None:
    key = _cache_key(path)
    with _TRUSTED_HOSTS_CACHE_LOCK:
        _TRUSTED_HOSTS_CACHE.pop(key, None)


def _decode_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _sanitize_short_text(val: Any, *, max_len: int = 128) -> str:
    text = _CONTROL_CHARS_RE.sub("", str(val or "")).strip()
    if len(text) > max_len:
        return text[:max_len]
    return text


def is_valid_trusted_fqdn(fqdn: Any) -> bool:
    """Strictly validate a lowercase FQDN (rejects wildcards, slashes, ports, uppercase, IPs, empty strings)."""
    if not isinstance(fqdn, str):
        return False
    if not fqdn or len(fqdn) > 253:
        return False
    if any(ch in fqdn for ch in _HOST_HEADER_FORBIDDEN_CHARS):
        return False
    if ".." in fqdn or fqdn.startswith(".") or fqdn.endswith("."):
        return False
    if not _VALID_FQDN_RE.fullmatch(fqdn):
        return False
    try:
        ipaddress.ip_address(fqdn)
        return False
    except ValueError:
        pass
    return True


def _normalize_dns_name(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", raw).strip().lower()
    if cleaned.endswith(".") and not cleaned.endswith(".."):
        cleaned = cleaned[:-1]
    if is_valid_trusted_fqdn(cleaned):
        return cleaned
    return ""


def is_tailscale_cgnat_ipv4(ip_str: Any) -> bool:
    """Return True iff `ip_str` is a valid host IPv4 address strictly inside Tailscale's 100.64.0.0/10 range."""
    if not isinstance(ip_str, str):
        return False
    raw = ip_str.strip()
    if not raw or "/" in raw or ":" in raw or any(ch.isspace() for ch in raw):
        return False
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if not isinstance(ip, ipaddress.IPv4Address):
        return False
    if ip not in TAILSCALE_CGNAT_NET:
        return False
    if ip == TAILSCALE_CGNAT_NET.network_address or ip == TAILSCALE_CGNAT_NET.broadcast_address:
        return False
    return True


def _is_loopback_client_ip(client_ip: Any) -> bool:
    """Strictly verify that a TCP peer `client_ip` is loopback (`127.0.0.0/8`, `::1`, or `::ffff:127.0.0.0/8`)."""
    if not isinstance(client_ip, str):
        return False
    raw = client_ip.strip()
    if not raw or len(raw) > 64:
        return False
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return bool(ip.ipv4_mapped.is_loopback)
    return False


def _validate_port(port: Any, *, name: str = "port") -> int:
    if isinstance(port, bool):
        raise ValueError(f"{name} 须为 1-65535 的整数端口")
    try:
        val = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 须为 1-65535 的整数端口") from exc
    if not (1 <= val <= 65535):
        raise ValueError(f"{name} 须为 1-65535 的整数端口")
    return val


def find_tailscale_cli(
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    is_file_fn: Callable[[Path], bool] | None = None,
) -> str | None:
    """Locate the system `tailscale` CLI across Windows, Linux, and macOS."""
    eff_env = os.environ if env is None else env
    eff_os = os.name if platform_name is None else platform_name
    eff_which = shutil.which if which_fn is None else which_fn
    eff_is_file = (lambda p: p.is_file()) if is_file_fn is None else is_file_fn

    found = eff_which("tailscale")
    if found:
        return str(found)
    if eff_os == "nt":
        found_exe = eff_which("tailscale.exe")
        if found_exe:
            return str(found_exe)

    candidates: list[str] = []
    if eff_os == "nt":
        program_files = eff_env.get("ProgramFiles") or r"C:\Program Files"
        program_files_x86 = eff_env.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
        local_app_data = eff_env.get("LOCALAPPDATA") or eff_env.get("LocalAppData") or ""
        candidates.extend(
            [
                r"C:\Program Files\Tailscale\tailscale.exe",
                os.path.join(program_files, "Tailscale", "tailscale.exe"),
                r"C:\Program Files (x86)\Tailscale\tailscale.exe",
                os.path.join(program_files_x86, "Tailscale", "tailscale.exe"),
            ]
        )
        if local_app_data:
            candidates.extend(
                [
                    os.path.join(local_app_data, "Tailscale", "tailscale.exe"),
                    os.path.join(local_app_data, "Programs", "Tailscale", "tailscale.exe"),
                    os.path.join(local_app_data, "Microsoft", "WindowsApps", "tailscale.exe"),
                ]
            )
    else:
        candidates.extend(
            [
                "/usr/bin/tailscale",
                "/usr/local/bin/tailscale",
                "/opt/homebrew/bin/tailscale",
                "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
            ]
        )

    seen: set[str] = set()
    for raw_path in candidates:
        if not raw_path:
            continue
        norm = os.path.normcase(os.path.abspath(raw_path)) if eff_os == "nt" else raw_path
        if norm in seen:
            continue
        seen.add(norm)
        try:
            if eff_is_file(Path(raw_path)):
                return raw_path
        except OSError:
            continue
    return None


def _assert_no_funnel_command(args: list[str]) -> None:
    """Hard security guard: physically refuse any CLI invocation attempting to invoke Tailscale Funnel."""
    for token in args[1:]:
        low = str(token or "").strip().lower()
        if low == "funnel" or low.startswith("--funnel") or low.startswith("-funnel"):
            raise ValueError("安全红线拦截：严禁调用任何 Tailscale Funnel 命令")


def _default_cli_runner(args: list[str], *, timeout: float = _DEFAULT_CLI_TIMEOUT) -> tuple[int, str, str]:
    _assert_no_funnel_command(args)
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": max(0.2, float(timeout)),
        "check": False,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = windows_creationflags()
    proc = subprocess.run(args, **popen_kwargs)
    return int(proc.returncode), _decode_text(proc.stdout), _decode_text(proc.stderr)


def _invoke_runner(
    runner: Callable[..., Any] | None,
    args: list[str],
    *,
    timeout: float = _DEFAULT_CLI_TIMEOUT,
) -> tuple[int, str, str, bool]:
    """Execute a CLI command via `runner` or subprocess. Returns `(returncode, stdout, stderr, not_found)`."""
    _assert_no_funnel_command(args)
    eff_timeout = max(0.2, float(timeout))
    try:
        if runner is None:
            rc, out, err = _default_cli_runner(args, timeout=eff_timeout)
            return rc, out, err, False

        res = _call_custom_runner(runner, args, eff_timeout)
    except FileNotFoundError as exc:
        return 127, "", _sanitize_short_text(exc, max_len=240), True
    except subprocess.TimeoutExpired:
        return 124, "", f"命令执行超时（>{eff_timeout:.1f}s）", False
    except ValueError:
        # Never swallow security guard errors (e.g. funnel command rejection).
        raise
    except OSError as exc:
        return 1, "", _sanitize_short_text(exc, max_len=240), False

    if isinstance(res, subprocess.CompletedProcess) or hasattr(res, "returncode"):
        return (
            int(getattr(res, "returncode", 0)),
            _decode_text(getattr(res, "stdout", "")),
            _decode_text(getattr(res, "stderr", "")),
            False,
        )
    if isinstance(res, (tuple, list)) and len(res) >= 3:
        return int(res[0]), _decode_text(res[1]), _decode_text(res[2]), False
    if isinstance(res, dict):
        return (
            int(res.get("returncode", 0)),
            _decode_text(res.get("stdout", "")),
            _decode_text(res.get("stderr", "")),
            False,
        )
    if isinstance(res, (str, bytes)):
        return 0, _decode_text(res), "", False
    raise TypeError(f"Unsupported runner return type: {type(res).__name__}")


def _call_custom_runner(runner: Callable[..., Any], args: list[str], timeout: float) -> Any:
    try:
        sig = inspect.signature(runner)
        params = list(sig.parameters.values())
    except (TypeError, ValueError):
        return runner(args, timeout=timeout)

    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    has_timeout_param = any(p.name == "timeout" for p in params)
    if has_timeout_param or has_var_kw:
        return runner(args, timeout=timeout)

    pos_params = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    if has_var_pos or len(pos_params) >= 2:
        return runner(args, timeout)
    return runner(args)


def _extract_valid_ips(raw_ips: Any) -> list[str]:
    if not isinstance(raw_ips, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_ips[:16]:
        raw = str(item or "").strip()
        if not raw or raw in seen:
            continue
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            continue
        norm = str(ip)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _first_cgnat_ipv4(ips: list[str]) -> str:
    for ip_str in ips:
        if is_tailscale_cgnat_ipv4(ip_str):
            return ip_str
    return ""


def _extract_tailnet_name(parsed: dict[str, Any], self_fqdn: str) -> str:
    current = parsed.get("CurrentTailnet")
    cur_dict = current if isinstance(current, dict) else {}

    for cand in (cur_dict.get("MagicDNSSuffix"), parsed.get("MagicDNSSuffix")):
        cleaned = _sanitize_short_text(cand, max_len=128).lower().strip(".")
        if cleaned and "@" not in cleaned and is_valid_trusted_fqdn(cleaned):
            return cleaned

    if self_fqdn and "." in self_fqdn:
        suffix = self_fqdn.split(".", 1)[1]
        if is_valid_trusted_fqdn(suffix):
            return suffix

    raw_name = _sanitize_short_text(cur_dict.get("Name"), max_len=128)
    if raw_name and "@" not in raw_name:
        return raw_name
    return ""


def _read_runtime_network_summary(state_dir: str | Path | None) -> dict[str, Any] | None:
    if state_dir is None:
        return None
    runtime_path = Path(state_dir) / RUNTIME_NETWORK_FILENAME
    try:
        st = os.lstat(runtime_path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    if st.st_size <= 0 or st.st_size > _MAX_RUNTIME_NETWORK_BYTES:
        return None
    try:
        raw = runtime_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    fqdn = data.get("tailscale_fqdn")
    if data.get("allow_funnel") is not False or not is_valid_trusted_fqdn(fqdn):
        return None
    return {
        "tailscale_fqdn": fqdn,
        "tailscale_ip": str(data.get("tailscale_ip") or ""),
        "tailscale_ips": _extract_valid_ips(data.get("tailscale_ips")),
        "relay_https_url": str(data.get("relay_https_url") or f"https://{fqdn}"),
        "mcp_https_url": str(data.get("mcp_https_url") or f"https://{fqdn}:{TAILSCALE_MCP_HTTPS_PORT}/mcp"),
        "allow_funnel": False,
        "updated_at": str(data.get("updated_at") or ""),
    }


def _build_setup_steps(
    *,
    installed: bool,
    running: bool,
    logged_in: bool,
    needs_login: bool,
    needs_machine_auth: bool,
    backend_state: str,
    self_fqdn: str,
    runtime_configured: bool,
) -> list[dict[str, Any]]:
    if not installed:
        return [
            {
                "step": 1,
                "key": "install",
                "title": "安装 Tailscale 客户端",
                "status": "current",
                "description": f"请前往官方下载页面安装 Tailscale 客户端（{TAILSCALE_DOWNLOAD_URL}），安装完成后点击刷新状态。",
                "url": TAILSCALE_DOWNLOAD_URL,
            },
            {
                "step": 2,
                "key": "login",
                "title": "登录您的 Tailscale 账号",
                "status": "pending",
                "description": "打开已安装的 Tailscale 客户端并登录同一个 Tailnet 账号。",
                "url": "",
            },
            {
                "step": 3,
                "key": "approve",
                "title": "确认设备加入 Tailnet",
                "status": "pending",
                "description": "如 Tailnet 开启了设备审批，请在管理后台批准当前设备加入。",
                "url": TAILSCALE_ADMIN_MACHINES_URL,
            },
            {
                "step": 4,
                "key": "serve",
                "title": "一键启用私网 HTTPS 代理",
                "status": "pending",
                "description": "就绪后点击「一键自动配置」，Avalon 将仅在 Tailnet 私网内开启 HTTPS（物理禁用公网 Funnel）。",
                "url": "",
            },
        ]

    if needs_login or (not running and not needs_machine_auth):
        step2_desc = (
            "请在系统托盘打开 Tailscale 客户端并完成账号登录。"
            if needs_login
            else f"Tailscale 服务当前处于 {backend_state} 状态，请在客户端中启动并连接 Tailscale。"
        )
        return [
            {
                "step": 1,
                "key": "install",
                "title": "安装 Tailscale 客户端",
                "status": "done",
                "description": "已检测到本机 Tailscale 客户端。",
                "url": TAILSCALE_DOWNLOAD_URL,
            },
            {
                "step": 2,
                "key": "login",
                "title": "登录并启动 Tailscale",
                "status": "current",
                "description": step2_desc,
                "url": "",
            },
            {
                "step": 3,
                "key": "approve",
                "title": "确认设备加入 Tailnet",
                "status": "pending",
                "description": "登录完成后，如提示需要设备审批，请在 Tailscale 控制台批准当前设备。",
                "url": TAILSCALE_ADMIN_MACHINES_URL,
            },
            {
                "step": 4,
                "key": "serve",
                "title": "一键启用私网 HTTPS 代理",
                "status": "pending",
                "description": "登录后点击「一键自动配置」，自动完成私网 HTTPS 与动态信任主机配置。",
                "url": "",
            },
        ]

    if needs_machine_auth:
        return [
            {
                "step": 1,
                "key": "install",
                "title": "安装 Tailscale 客户端",
                "status": "done",
                "description": "已检测到本机 Tailscale 客户端。",
                "url": TAILSCALE_DOWNLOAD_URL,
            },
            {
                "step": 2,
                "key": "login",
                "title": "登录您的 Tailscale 账号",
                "status": "done",
                "description": "已完成账号认证。",
                "url": "",
            },
            {
                "step": 3,
                "key": "approve",
                "title": "审批当前设备加入 Tailnet",
                "status": "current",
                "description": f"当前设备正在等待 Tailnet 管理员批准，请前往控制台完成审批（{TAILSCALE_ADMIN_MACHINES_URL}）后刷新状态。",
                "url": TAILSCALE_ADMIN_MACHINES_URL,
            },
            {
                "step": 4,
                "key": "serve",
                "title": "一键启用私网 HTTPS 代理",
                "status": "pending",
                "description": "设备获批在线后，点击「一键自动配置」即可自动配置私网 HTTPS。",
                "url": "",
            },
        ]

    if logged_in and self_fqdn:
        step4_status = "done" if runtime_configured else "current"
        step4_desc = (
            f"已为本机域名 {self_fqdn} 配置 Tailnet 私网 HTTPS 与动态信任主机（已禁用公网 Funnel）。"
            if runtime_configured
            else f"已识别本机域名 {self_fqdn}，点击「一键自动配置」即可自动配置私网 HTTPS 并启用免手工信任主机。"
        )
        return [
            {
                "step": 1,
                "key": "install",
                "title": "安装 Tailscale 客户端",
                "status": "done",
                "description": "已检测到本机 Tailscale 客户端。",
                "url": TAILSCALE_DOWNLOAD_URL,
            },
            {
                "step": 2,
                "key": "login",
                "title": "登录您的 Tailscale 账号",
                "status": "done",
                "description": "Tailscale 已在线运行。",
                "url": "",
            },
            {
                "step": 3,
                "key": "approve",
                "title": "确认设备加入 Tailnet",
                "status": "done",
                "description": "当前设备已获得 Tailnet 信任并在线。",
                "url": TAILSCALE_ADMIN_MACHINES_URL,
            },
            {
                "step": 4,
                "key": "serve",
                "title": "一键启用私网 HTTPS 代理",
                "status": step4_status,
                "description": step4_desc,
                "url": "",
            },
        ]

    return [
        {
            "step": 1,
            "key": "install",
            "title": "安装 Tailscale 客户端",
            "status": "done",
            "description": "已检测到本机 Tailscale 客户端。",
            "url": TAILSCALE_DOWNLOAD_URL,
        },
        {
            "step": 2,
            "key": "login",
            "title": "登录您的 Tailscale 账号",
            "status": "done" if running else "current",
            "description": "请确认 Tailscale 已启用 MagicDNS 并获取本机 .ts.net 域名。",
            "url": "",
        },
        {
            "step": 3,
            "key": "approve",
            "title": "确认设备加入 Tailnet",
            "status": "current" if running else "pending",
            "description": "当前尚未获取到有效的 MagicDNS 域名，请在 Tailscale 控制台开启 MagicDNS 后刷新。",
            "url": TAILSCALE_ADMIN_MACHINES_URL,
        },
        {
            "step": 4,
            "key": "serve",
            "title": "一键启用私网 HTTPS 代理",
            "status": "pending",
            "description": "获取本机域名后即可一键启用私网 HTTPS 代理。",
            "url": "",
        },
    ]


def _status_summary_zh(
    *,
    installed: bool,
    running: bool,
    logged_in: bool,
    needs_login: bool,
    needs_machine_auth: bool,
    backend_state: str,
    self_fqdn: str,
    online_peer_count: int,
) -> str:
    if not installed:
        return "本机尚未安装 Tailscale，请先通过官方链接下载安装。"
    if needs_login:
        return "Tailscale 已安装但尚未登录，请在客户端中完成登录。"
    if needs_machine_auth:
        return "Tailscale 已登录，正在等待 Tailnet 设备审批（NeedsMachineAuth）。"
    if not running:
        return f"Tailscale 服务未运行（当前状态：{backend_state}），请启动客户端后重试。"
    if logged_in and self_fqdn:
        return f"Tailscale 已在线（{self_fqdn}），同 Tailnet 在线节点 {online_peer_count} 台。"
    if logged_in:
        return "Tailscale 已在线，但未检测到有效的 MagicDNS 域名。"
    return f"Tailscale 当前状态为 {backend_state}，尚未就绪。"


def inspect_tailscale_status(
    state_dir: str | Path | None = None,
    *,
    runner: Callable[..., Any] | None = None,
    timeout: float = _DEFAULT_CLI_TIMEOUT,
) -> dict[str, Any]:
    """Inspect local Tailscale status via read-only `tailscale status --json`."""
    cli = find_tailscale_cli()
    if runner is None and not cli:
        steps = _build_setup_steps(
            installed=False,
            running=False,
            logged_in=False,
            needs_login=False,
            needs_machine_auth=False,
            backend_state="NotInstalled",
            self_fqdn="",
            runtime_configured=False,
        )
        return {
            "installed": False,
            "running": False,
            "logged_in": False,
            "needs_approval": False,
            "needs_login": False,
            "needs_machine_auth": False,
            "backend_state": "NotInstalled",
            "self_fqdn": "",
            "self_ips": [],
            "self_ipv4": "",
            "tailnet_name": "",
            "peers": [],
            "online_peer_count": 0,
            "total_peer_count": 0,
            "download_url": TAILSCALE_DOWNLOAD_URL,
            "setup_steps": steps,
            "ready_for_auto_setup": False,
            "runtime_network": _read_runtime_network_summary(state_dir),
            "summary_zh": _status_summary_zh(
                installed=False,
                running=False,
                logged_in=False,
                needs_login=False,
                needs_machine_auth=False,
                backend_state="NotInstalled",
                self_fqdn="",
                online_peer_count=0,
            ),
            "cli_path": "",
            "error": "",
        }

    cmd_exe = cli or "tailscale"
    rc, stdout, stderr, not_found = _invoke_runner(runner, [cmd_exe, "status", "--json"], timeout=timeout)
    if not_found:
        steps = _build_setup_steps(
            installed=False,
            running=False,
            logged_in=False,
            needs_login=False,
            needs_machine_auth=False,
            backend_state="NotInstalled",
            self_fqdn="",
            runtime_configured=False,
        )
        return {
            "installed": False,
            "running": False,
            "logged_in": False,
            "needs_approval": False,
            "needs_login": False,
            "needs_machine_auth": False,
            "backend_state": "NotInstalled",
            "self_fqdn": "",
            "self_ips": [],
            "self_ipv4": "",
            "tailnet_name": "",
            "peers": [],
            "online_peer_count": 0,
            "total_peer_count": 0,
            "download_url": TAILSCALE_DOWNLOAD_URL,
            "setup_steps": steps,
            "ready_for_auto_setup": False,
            "runtime_network": _read_runtime_network_summary(state_dir),
            "summary_zh": _status_summary_zh(
                installed=False,
                running=False,
                logged_in=False,
                needs_login=False,
                needs_machine_auth=False,
                backend_state="NotInstalled",
                self_fqdn="",
                online_peer_count=0,
            ),
            "cli_path": "",
            "error": "",
        }

    parsed: dict[str, Any] | None = None
    if stdout.strip():
        try:
            obj = json.loads(stdout)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None

    runtime_summary = _read_runtime_network_summary(state_dir)

    if parsed is None:
        err_msg = _sanitize_short_text(stderr or stdout, max_len=240)
        low_err = err_msg.lower()
        if "stopped" in low_err or "not running" in low_err or "failed to connect" in low_err:
            backend_state = "Stopped"
        elif "needslogin" in low_err or "logged out" in low_err:
            backend_state = "NeedsLogin"
        else:
            backend_state = "Error" if rc != 0 else "Unknown"
        needs_login = backend_state == "NeedsLogin"
        steps = _build_setup_steps(
            installed=True,
            running=False,
            logged_in=False,
            needs_login=needs_login,
            needs_machine_auth=False,
            backend_state=backend_state,
            self_fqdn="",
            runtime_configured=False,
        )
        return {
            "installed": True,
            "running": False,
            "logged_in": False,
            "needs_approval": needs_login,
            "needs_login": needs_login,
            "needs_machine_auth": False,
            "backend_state": backend_state,
            "self_fqdn": "",
            "self_ips": [],
            "self_ipv4": "",
            "tailnet_name": "",
            "peers": [],
            "online_peer_count": 0,
            "total_peer_count": 0,
            "download_url": TAILSCALE_DOWNLOAD_URL,
            "setup_steps": steps,
            "ready_for_auto_setup": False,
            "runtime_network": runtime_summary,
            "summary_zh": _status_summary_zh(
                installed=True,
                running=False,
                logged_in=False,
                needs_login=needs_login,
                needs_machine_auth=False,
                backend_state=backend_state,
                self_fqdn="",
                online_peer_count=0,
            ),
            "cli_path": cmd_exe,
            "error": err_msg,
        }

    backend_state = _sanitize_short_text(parsed.get("BackendState"), max_len=64) or "Unknown"
    low_state = backend_state.lower()
    needs_login = low_state == "needslogin"
    needs_machine_auth = low_state == "needsmachineauth"
    needs_approval = needs_login or needs_machine_auth

    self_info = parsed.get("Self") if isinstance(parsed.get("Self"), dict) else {}
    raw_self_ips = self_info.get("TailscaleIPs")
    if not isinstance(raw_self_ips, list):
        raw_self_ips = parsed.get("TailscaleIPs")
    self_ips = _extract_valid_ips(raw_self_ips)
    self_ipv4 = _first_cgnat_ipv4(self_ips)
    self_fqdn = _normalize_dns_name(self_info.get("DNSName"))
    tailnet_name = _extract_tailnet_name(parsed, self_fqdn)

    running = low_state == "running"
    logged_in = bool(
        running
        and not needs_approval
        and (bool(self_ips) or bool(self_fqdn) or bool(self_info.get("Online")))
    )

    raw_peers = parsed.get("Peer")
    online_peers: list[dict[str, Any]] = []
    total_peer_count = 0
    if isinstance(raw_peers, dict):
        for _, p_obj in list(raw_peers.items())[:256]:
            if not isinstance(p_obj, dict):
                continue
            total_peer_count += 1
            is_online = bool(p_obj.get("Online"))
            if not is_online:
                continue
            p_ips = _extract_valid_ips(p_obj.get("TailscaleIPs"))
            p_ipv4 = _first_cgnat_ipv4(p_ips)
            p_dns = _normalize_dns_name(p_obj.get("DNSName"))
            p_host = _sanitize_short_text(p_obj.get("HostName"), max_len=96)
            p_os = _sanitize_short_text(p_obj.get("OS"), max_len=32).lower()
            online_peers.append(
                {
                    "hostname": p_host,
                    "dns_name": p_dns,
                    "ips": p_ips,
                    "ipv4": p_ipv4,
                    "online": True,
                    "os": p_os,
                }
            )
    online_peers.sort(key=lambda item: (item["hostname"].lower(), item["dns_name"], item["ipv4"]))

    runtime_configured = bool(
        runtime_summary is not None
        and self_fqdn
        and runtime_summary.get("tailscale_fqdn") == self_fqdn
        and runtime_summary.get("allow_funnel") is False
    )
    steps = _build_setup_steps(
        installed=True,
        running=running,
        logged_in=logged_in,
        needs_login=needs_login,
        needs_machine_auth=needs_machine_auth,
        backend_state=backend_state,
        self_fqdn=self_fqdn,
        runtime_configured=runtime_configured,
    )

    return {
        "installed": True,
        "running": running,
        "logged_in": logged_in,
        "needs_approval": needs_approval,
        "needs_login": needs_login,
        "needs_machine_auth": needs_machine_auth,
        "backend_state": backend_state,
        "self_fqdn": self_fqdn,
        "self_ips": self_ips,
        "self_ipv4": self_ipv4,
        "tailnet_name": tailnet_name,
        "peers": online_peers,
        "online_peer_count": len(online_peers),
        "total_peer_count": total_peer_count,
        "download_url": TAILSCALE_DOWNLOAD_URL,
        "setup_steps": steps,
        "ready_for_auto_setup": bool(running and logged_in and not needs_approval and bool(self_fqdn)),
        "runtime_network": runtime_summary,
        "summary_zh": _status_summary_zh(
            installed=True,
            running=running,
            logged_in=logged_in,
            needs_login=needs_login,
            needs_machine_auth=needs_machine_auth,
            backend_state=backend_state,
            self_fqdn=self_fqdn,
            online_peer_count=len(online_peers),
        ),
        "cli_path": cmd_exe,
        "error": _sanitize_short_text(stderr, max_len=240) if rc != 0 else "",
    }


def _is_truthy_funnel_value(val: Any) -> bool:
    """Fail-closed truthiness check for AllowFunnel entries."""
    if val is None or val is False:
        return False
    if val is True:
        return True
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() not in {"", "false", "0", "no", "off", "none", "null"}
    if isinstance(val, dict):
        return any(_is_truthy_funnel_value(v) for v in val.values())
    if isinstance(val, (list, tuple, set)):
        return any(_is_truthy_funnel_value(v) for v in val)
    return True


def _collect_allow_funnel_entries(obj: Any, *, prefix: str = "") -> list[str]:
    """Recursively find any truthy `AllowFunnel` configuration entries (top-level or nested)."""
    hits: list[str] = []
    if not isinstance(obj, dict):
        return hits

    for key, val in obj.items():
        key_str = str(key)
        path_prefix = f"{prefix}.{key_str}" if prefix else key_str
        if key_str.lower() == "allowfunnel":
            if isinstance(val, dict):
                for host_port, enabled in val.items():
                    if _is_truthy_funnel_value(enabled):
                        entry_label = f"{prefix}.{host_port}" if prefix else str(host_port)
                        hits.append(_sanitize_short_text(entry_label, max_len=160))
            elif _is_truthy_funnel_value(val):
                hits.append(_sanitize_short_text(path_prefix, max_len=160))
        elif isinstance(val, dict):
            hits.extend(_collect_allow_funnel_entries(val, prefix=path_prefix))
    return hits


def _extract_web_proxies(parsed: dict[str, Any]) -> dict[str, dict[str, str]]:
    web = parsed.get("Web")
    if not isinstance(web, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for host_port, cfg in list(web.items())[:64]:
        if not isinstance(cfg, dict):
            continue
        handlers = cfg.get("Handlers")
        if not isinstance(handlers, dict):
            continue
        routes: dict[str, str] = {}
        for mount_path, h_cfg in list(handlers.items())[:32]:
            if isinstance(h_cfg, dict) and h_cfg.get("Proxy"):
                routes[_sanitize_short_text(mount_path, max_len=128)] = _sanitize_short_text(
                    h_cfg.get("Proxy"), max_len=256
                )
        out[_sanitize_short_text(host_port, max_len=256)] = routes
    return out


def inspect_serve_status(
    *,
    runner: Callable[..., Any] | None = None,
    timeout: float = _DEFAULT_CLI_TIMEOUT,
) -> dict[str, Any]:
    """Parse `tailscale serve status --json` and strictly detect any truthy `AllowFunnel` entry."""
    cli = find_tailscale_cli()
    if runner is None and not cli:
        return {
            "ok": False,
            "installed": False,
            "allow_funnel": False,
            "funnel_enabled": False,
            "funnel_blocked": False,
            "funnel_entries": [],
            "tcp_ports": [],
            "web_proxies": {},
            "error": "未检测到 Tailscale CLI",
        }

    cmd_exe = cli or "tailscale"
    rc, stdout, stderr, not_found = _invoke_runner(
        runner, [cmd_exe, "serve", "status", "--json"], timeout=timeout
    )
    if not_found:
        return {
            "ok": False,
            "installed": False,
            "allow_funnel": False,
            "funnel_enabled": False,
            "funnel_blocked": False,
            "funnel_entries": [],
            "tcp_ports": [],
            "web_proxies": {},
            "error": "未检测到 Tailscale CLI",
        }

    if rc != 0:
        return {
            "ok": False,
            "installed": True,
            "allow_funnel": False,
            "funnel_enabled": False,
            "funnel_blocked": False,
            "funnel_entries": [],
            "tcp_ports": [],
            "web_proxies": {},
            "error": _sanitize_short_text(stderr or stdout, max_len=240)
            or f"tailscale serve status 返回错误码 {rc}",
        }

    stripped = stdout.strip()
    if not stripped or stripped == "null":
        parsed: dict[str, Any] = {}
    else:
        try:
            obj = json.loads(stripped)
        except ValueError as exc:
            return {
                "ok": False,
                "installed": True,
                "allow_funnel": False,
                "funnel_enabled": False,
                "funnel_blocked": False,
                "funnel_entries": [],
                "tcp_ports": [],
                "web_proxies": {},
                "error": f"无法解析 tailscale serve status JSON：{_sanitize_short_text(exc, max_len=160)}",
            }
        if obj is None:
            parsed = {}
        elif isinstance(obj, dict):
            parsed = obj
        else:
            return {
                "ok": False,
                "installed": True,
                "allow_funnel": False,
                "funnel_enabled": False,
                "funnel_blocked": False,
                "funnel_entries": [],
                "tcp_ports": [],
                "web_proxies": {},
                "error": "tailscale serve status 输出结构异常（非 JSON 对象）",
            }

    funnel_entries = _collect_allow_funnel_entries(parsed)
    allow_funnel = bool(funnel_entries)
    tcp_raw = parsed.get("TCP")
    tcp_ports = (
        sorted(_sanitize_short_text(k, max_len=16) for k in tcp_raw.keys())
        if isinstance(tcp_raw, dict)
        else []
    )
    web_proxies = _extract_web_proxies(parsed)

    return {
        "ok": True,
        "installed": True,
        "allow_funnel": allow_funnel,
        "funnel_enabled": allow_funnel,
        "funnel_blocked": allow_funnel,
        "funnel_entries": funnel_entries,
        "tcp_ports": tcp_ports,
        "web_proxies": web_proxies,
        "error": "",
    }


def _funnel_blocked_response(
    *,
    ts_status: dict[str, Any],
    serve_status: dict[str, Any],
    commands: list[list[str]] | None = None,
) -> dict[str, Any]:
    entries = list(serve_status.get("funnel_entries") or [])
    entry_hint = f"（命中条目：{', '.join(entries)}）" if entries else ""
    alert = (
        f"安全熔断：检测到 Tailscale Funnel 公网暴露处于开启状态{entry_hint}。"
        "Avalon 物理禁止经由公网 Funnel 暴露本地服务，已立即拒绝代理且未写入受信任网络配置。"
        "请先关闭所有 Tailscale Funnel 规则后再重试。"
    )
    return {
        "ok": False,
        "funnel_blocked": True,
        "applied": False,
        "allow_funnel": True,
        "funnel_entries": entries,
        "security_alert": alert,
        "error": alert,
        "commands": commands or [],
        "status": ts_status,
        "serve_status": serve_status,
    }


def ensure_tailscale_serve(
    state_dir: str | Path,
    *,
    relay_port: int = DEFAULT_RELAY_PORT,
    mcp_port: int = DEFAULT_MCP_PORT,
    apply: bool = True,
    runner: Callable[..., Any] | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Verify Funnel is OFF, configure private Tailnet HTTPS Serve (`:443` & `:8443`), and atomically persist `runtime-network.json`."""
    relay_p = _validate_port(relay_port, name="relay_port")
    mcp_p = _validate_port(mcp_port, name="mcp_port")
    state_path = Path(state_dir)

    ts_status = inspect_tailscale_status(state_dir=state_path, runner=runner, timeout=timeout)
    if not ts_status.get("installed"):
        return {
            "ok": False,
            "funnel_blocked": False,
            "applied": False,
            "allow_funnel": False,
            "error": "未检测到 Tailscale 客户端，请先安装并登录 Tailscale。",
            "setup_steps": ts_status.get("setup_steps", []),
            "status": ts_status,
            "commands": [],
        }
    if not ts_status.get("running") or not ts_status.get("logged_in") or ts_status.get("needs_approval"):
        return {
            "ok": False,
            "funnel_blocked": False,
            "applied": False,
            "allow_funnel": False,
            "error": ts_status.get("summary_zh") or "Tailscale 尚未登录或正在等待设备审批，暂无法配置私网 HTTPS。",
            "setup_steps": ts_status.get("setup_steps", []),
            "status": ts_status,
            "commands": [],
        }

    self_fqdn = str(ts_status.get("self_fqdn") or "")
    if not is_valid_trusted_fqdn(self_fqdn):
        return {
            "ok": False,
            "funnel_blocked": False,
            "applied": False,
            "allow_funnel": False,
            "error": "未获取到合法的本机 Tailscale MagicDNS 域名，请在 Tailscale 控制台启用 MagicDNS 后重试。",
            "setup_steps": ts_status.get("setup_steps", []),
            "status": ts_status,
            "commands": [],
        }

    # Pre-flight Funnel hard circuit breaker (Fail-Closed).
    serve_before = inspect_serve_status(runner=runner, timeout=timeout)
    if serve_before.get("allow_funnel"):
        return _funnel_blocked_response(ts_status=ts_status, serve_status=serve_before)
    if not serve_before.get("ok"):
        return {
            "ok": False,
            "funnel_blocked": False,
            "applied": False,
            "allow_funnel": False,
            "error": f"无法确认 Tailscale Funnel 状态（安全熔断已中止）：{serve_before.get('error') or '未知错误'}",
            "status": ts_status,
            "serve_status": serve_before,
            "commands": [],
        }

    cmd_exe = str(ts_status.get("cli_path") or find_tailscale_cli() or "tailscale")
    planned_commands: list[list[str]] = [
        [cmd_exe, "serve", "--bg", f"--https={TAILSCALE_RELAY_HTTPS_PORT}", f"http://127.0.0.1:{relay_p}"],
        [cmd_exe, "serve", "--bg", f"--https={TAILSCALE_MCP_HTTPS_PORT}", f"http://127.0.0.1:{mcp_p}"],
    ]
    for cmd in planned_commands:
        _assert_no_funnel_command(cmd)

    relay_https_url = f"https://{self_fqdn}"
    mcp_https_url = f"https://{self_fqdn}:{TAILSCALE_MCP_HTTPS_PORT}/mcp"
    self_ips = list(ts_status.get("self_ips") or [])
    self_ipv4 = str(ts_status.get("self_ipv4") or _first_cgnat_ipv4(self_ips))

    if not apply:
        return {
            "ok": True,
            "funnel_blocked": False,
            "applied": False,
            "dry_run": True,
            "allow_funnel": False,
            "tailscale_fqdn": self_fqdn,
            "tailscale_ip": self_ipv4,
            "tailscale_ips": self_ips,
            "relay_https_url": relay_https_url,
            "mcp_https_url": mcp_https_url,
            "commands": planned_commands,
            "status": ts_status,
            "serve_status": serve_before,
        }

    executed_commands: list[list[str]] = []
    for cmd in planned_commands:
        rc, out, err, not_found = _invoke_runner(runner, cmd, timeout=timeout)
        executed_commands.append(cmd)
        if not_found or rc != 0:
            detail = _sanitize_short_text(err or out, max_len=240) or f"exit={rc}"
            return {
                "ok": False,
                "funnel_blocked": False,
                "applied": False,
                "allow_funnel": False,
                "error": f"执行 tailscale serve 失败：{detail}",
                "commands": executed_commands,
                "status": ts_status,
                "serve_status": serve_before,
            }

    # Post-flight Funnel hard verification before writing runtime-network.json.
    serve_after = inspect_serve_status(runner=runner, timeout=timeout)
    if serve_after.get("allow_funnel"):
        return _funnel_blocked_response(
            ts_status=ts_status, serve_status=serve_after, commands=executed_commands
        )
    if not serve_after.get("ok"):
        return {
            "ok": False,
            "funnel_blocked": False,
            "applied": False,
            "allow_funnel": False,
            "error": f"配置后校验 Tailscale Serve 状态失败（已拒绝写入信任配置）：{serve_after.get('error') or '未知错误'}",
            "commands": executed_commands,
            "status": ts_status,
            "serve_status": serve_after,
        }

    runtime_path = state_path / RUNTIME_NETWORK_FILENAME
    if runtime_path.is_symlink():
        return {
            "ok": False,
            "funnel_blocked": False,
            "applied": False,
            "allow_funnel": False,
            "error": "拒绝通过符号链接写入 runtime-network.json",
            "commands": executed_commands,
            "status": ts_status,
            "serve_status": serve_after,
        }

    runtime_payload = {
        "version": 1,
        "tailscale_fqdn": self_fqdn,
        "tailscale_ip": self_ipv4,
        "tailscale_ips": self_ips,
        "tailnet_name": str(ts_status.get("tailnet_name") or ""),
        "relay_port": relay_p,
        "mcp_port": mcp_p,
        "relay_https_url": relay_https_url,
        "mcp_https_url": mcp_https_url,
        "allow_funnel": False,
        "updated_at": timestamp(),
    }
    encoded = json.dumps(runtime_payload, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(runtime_path, encoded, mode=0o600, create_parents=True)
    _invalidate_trusted_host_cache(runtime_path)

    return {
        "ok": True,
        "funnel_blocked": False,
        "applied": True,
        "allow_funnel": False,
        "tailscale_fqdn": self_fqdn,
        "tailscale_ip": self_ipv4,
        "tailscale_ips": self_ips,
        "relay_https_url": relay_https_url,
        "mcp_https_url": mcp_https_url,
        "runtime_network_path": str(runtime_path),
        "runtime_network": runtime_payload,
        "commands": executed_commands,
        "status": ts_status,
        "serve_status": serve_after,
    }


def load_runtime_trusted_hosts(state_dir: str | Path | None) -> frozenset[str]:
    """Hot-reload exact trusted hostnames from `<state_dir>/runtime-network.json` with `(mtime_ns, size)` caching.

    Fail-closed rules:
    - Missing file, symlink, unreadable file, oversized file (>64 KiB), or invalid JSON -> `frozenset()`.
    - `allow_funnel` MUST be strictly `False` (`is False`); any other value -> `frozenset()`.
    - `tailscale_fqdn` MUST pass strict lowercase FQDN validation (no `*`, `/`, spaces, ports, or empty string).
    """
    if state_dir is None:
        return frozenset()
    runtime_path = Path(state_dir) / RUNTIME_NETWORK_FILENAME
    key = _cache_key(runtime_path)

    try:
        st = os.lstat(runtime_path)
    except OSError:
        with _TRUSTED_HOSTS_CACHE_LOCK:
            _TRUSTED_HOSTS_CACHE.pop(key, None)
        return frozenset()

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        with _TRUSTED_HOSTS_CACHE_LOCK:
            _TRUSTED_HOSTS_CACHE.pop(key, None)
        return frozenset()

    sig = (int(st.st_mtime_ns), int(st.st_size))
    with _TRUSTED_HOSTS_CACHE_LOCK:
        cached = _TRUSTED_HOSTS_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            _TRUSTED_HOSTS_CACHE.move_to_end(key)
            return cached[1]

    result: frozenset[str] = frozenset()
    if 0 < st.st_size <= _MAX_RUNTIME_NETWORK_BYTES:
        try:
            raw_text = runtime_path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and parsed.get("allow_funnel") is False:
            fqdn = parsed.get("tailscale_fqdn")
            if isinstance(fqdn, str) and is_valid_trusted_fqdn(fqdn):
                result = frozenset((fqdn,))

    with _TRUSTED_HOSTS_CACHE_LOCK:
        _TRUSTED_HOSTS_CACHE[key] = (sig, result)
        _TRUSTED_HOSTS_CACHE.move_to_end(key)
        while len(_TRUSTED_HOSTS_CACHE) > _MAX_TRUSTED_CACHE_ENTRIES:
            _TRUSTED_HOSTS_CACHE.popitem(last=False)
    return result


def is_trusted_loopback_proxy_host(
    state_dir: str | Path | None,
    host_header: str | None,
    client_ip: str | None,
) -> bool:
    """Permit runtime-trusted FQDN `Host` header ONLY when `client_ip` is loopback (anti-DNS-Rebinding)."""
    if state_dir is None or not _is_loopback_client_ip(client_ip):
        return False
    if not isinstance(host_header, str):
        return False
    raw = host_header.strip()
    if not raw or len(raw) > 255 or raw.endswith(":"):
        return False
    if any(ch in raw for ch in _HOST_HEADER_FORBIDDEN_CHARS) or "[" in raw or "]" in raw:
        return False
    try:
        parsed = urlsplit(f"http://{raw}")
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        return False

    hostname = (parsed.hostname or "").strip().lower()
    if hostname.endswith(".") and not hostname.endswith(".."):
        hostname = hostname[:-1]
    if not is_valid_trusted_fqdn(hostname):
        return False

    trusted = load_runtime_trusted_hosts(state_dir)
    return hostname in trusted


def _default_probe_peer_healthz(url: str, timeout: float) -> dict[str, Any] | None:
    """Bounded direct `GET /peer/healthz` strictly restricted to `100.64.0.0/10` (zero HTTP redirects)."""
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.path != "/peer/healthz":
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    host = (parsed.hostname or "").strip()
    if not is_tailscale_cgnat_ipv4(host):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None or not (1 <= port <= 65535):
        return None

    eff_timeout = max(0.05, min(float(timeout), 5.0))
    conn = http.client.HTTPConnection(host, port, timeout=eff_timeout)
    try:
        conn.request("GET", "/peer/healthz", headers={"Accept": "application/json", "Connection": "close"})
        resp = conn.getresponse()
        if not (200 <= resp.status < 300):
            return None
        raw = resp.read(_MAX_HEALTHZ_BODY_BYTES + 1)
        if not raw or len(raw) > _MAX_HEALTHZ_BODY_BYTES:
            return None
        body = json.loads(raw.decode("utf-8"))
        if isinstance(body, dict) and body.get("ok") is True:
            return body
        return None
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _invoke_probe_fn(probe_fn: Callable[..., Any], url: str, timeout: float) -> dict[str, Any] | None:
    try:
        sig = inspect.signature(probe_fn)
        params = list(sig.parameters.values())
    except (TypeError, ValueError):
        return probe_fn(url, timeout)

    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    has_timeout_param = any(p.name == "timeout" for p in params)
    pos_params = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    if has_timeout_param or has_var_kw:
        return probe_fn(url, timeout=timeout)
    if has_var_pos or len(pos_params) >= 2:
        return probe_fn(url, timeout)
    return probe_fn(url)


def discover_tailscale_avalon_peers(
    state_dir: str | Path | None = None,
    *,
    peer_port: int = DEFAULT_PEER_PORT,
    timeout: float = 0.8,
    max_workers: int = 8,
    runner: Callable[..., Any] | None = None,
    probe_fn: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Concurrently probe online Tailnet peers' `100.64.0.0/10` IPs for Avalon `/peer/healthz`."""
    port = _validate_port(peer_port, name="peer_port")
    eff_timeout = max(0.05, min(float(timeout), 5.0))
    status = inspect_tailscale_status(state_dir=state_dir, runner=runner, timeout=max(eff_timeout, 2.0))
    if not status.get("running") or not status.get("logged_in"):
        return []

    self_cgnat_ips = {ip for ip in (status.get("self_ips") or []) if is_tailscale_cgnat_ipv4(ip)}
    candidates: list[tuple[str, dict[str, Any]]] = []
    seen_ips: set[str] = set()

    for peer in status.get("peers") or []:
        if not isinstance(peer, dict) or not peer.get("online"):
            continue
        raw_ips = peer.get("ips") if isinstance(peer.get("ips"), list) else []
        for ip_str in raw_ips:
            # Strict SSRF defense: NEVER probe anything outside 100.64.0.0/10.
            if not is_tailscale_cgnat_ipv4(ip_str):
                continue
            if ip_str in self_cgnat_ips or ip_str in seen_ips:
                continue
            seen_ips.add(ip_str)
            candidates.append((ip_str, peer))
            break
        if len(candidates) >= _MAX_DISCOVER_PEERS:
            break

    if not candidates:
        return []

    eff_probe = _default_probe_peer_healthz if probe_fn is None else probe_fn

    def _probe_one(ip_str: str, peer_meta: dict[str, Any]) -> dict[str, Any] | None:
        # Defense-in-depth re-check immediately before probe dispatch.
        if not is_tailscale_cgnat_ipv4(ip_str):
            return None
        healthz_url = f"http://{ip_str}:{port}/peer/healthz"
        t0 = time.monotonic()
        try:
            body = _invoke_probe_fn(eff_probe, healthz_url, eff_timeout)
        except Exception:
            return None
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        if not isinstance(body, dict) or body.get("ok") is not True:
            return None

        reported_port = port
        try:
            raw_rp = body.get("peer_port")
            if raw_rp is not None and not isinstance(raw_rp, bool):
                rp = int(raw_rp)
                if 1 <= rp <= 65535:
                    reported_port = rp
        except (TypeError, ValueError):
            reported_port = port

        return {
            "ip": ip_str,
            "peer_port": reported_port,
            "endpoint_url": f"http://{ip_str}:{reported_port}",
            "healthz_url": healthz_url,
            "hostname": _sanitize_short_text(peer_meta.get("hostname"), max_len=96),
            "dns_name": _normalize_dns_name(peer_meta.get("dns_name")),
            "os": _sanitize_short_text(peer_meta.get("os"), max_len=32).lower(),
            "online": True,
            "node_id": _sanitize_short_text(body.get("node_id"), max_len=128),
            "service": _sanitize_short_text(body.get("service") or "avalon-peer-endpoint", max_len=64),
            "ed25519_pub": _sanitize_short_text(body.get("ed25519_pub"), max_len=128),
            "pair_open": bool(body.get("pair_open", False)),
            "version": body.get("version"),
            "rtt_ms": elapsed_ms,
        }

    discovered: list[dict[str, Any]] = []
    worker_count = max(1, min(int(max_workers), len(candidates)))
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="avalon-ts-probe") as pool:
        futures = [pool.submit(_probe_one, ip_str, meta) for ip_str, meta in candidates]
        for fut in as_completed(futures):
            try:
                item = fut.result()
            except Exception:
                item = None
            if item is not None:
                discovered.append(item)

    discovered.sort(key=lambda item: (item["rtt_ms"], item["hostname"].lower(), item["ip"]))
    return discovered


def _require_owner(server: Any, actor: str) -> None:
    store = getattr(server, "store", None)
    if store is not None and hasattr(store, "check_access"):
        store.check_access(actor)
    owner_id = getattr(store, "owner_id", None) if store is not None else getattr(server, "owner_id", None)
    if getattr(server, "worker_only", False) or not actor or not owner_id or actor != owner_id:
        raise Fault(403, "Tailscale 自动化配置仅面向本机机主")


def _resolve_server_state_dir(server: Any) -> Path | None:
    raw = getattr(server, "state", None)
    if raw is None:
        raw = getattr(server, "state_dir", None)
    return Path(raw) if raw is not None else None


def _resolve_default_relay_port(server: Any) -> int:
    srv_port = getattr(server, "server_port", None)
    try:
        if srv_port is not None and not isinstance(srv_port, bool):
            val = int(srv_port)
            if 1 <= val <= 65535:
                return val
    except (TypeError, ValueError):
        pass
    return DEFAULT_RELAY_PORT


def _resolve_default_mcp_port(server: Any) -> int:
    mcp_port = getattr(server, "mcp_port", None)
    try:
        if mcp_port is not None and not isinstance(mcp_port, bool):
            val = int(mcp_port)
            if 1 <= val <= 65535:
                return val
    except (TypeError, ValueError):
        pass
    return DEFAULT_MCP_PORT


def _resolve_default_peer_port(server: Any) -> int:
    peer_srv = getattr(server, "peer_server", None)
    srv_port = getattr(peer_srv, "server_port", None) if peer_srv is not None else getattr(server, "peer_port", None)
    try:
        if srv_port is not None and not isinstance(srv_port, bool):
            val = int(srv_port)
            if 1 <= val <= 65535:
                return val
    except (TypeError, ValueError):
        pass
    return DEFAULT_PEER_PORT


def handle_tailscale_http(
    server: Any,
    actor: str,
    method: str,
    path: str,
    data: dict[str, Any] | None = None,
    query: str = "",
    *,
    runner: Callable[..., Any] | None = None,
    probe_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Owner-only HTTP dispatcher for `/api/tailscale/status`, `/api/tailscale/auto-setup`, and `/api/tailscale/discover-peers`."""
    _ = query
    _require_owner(server, actor)

    req_method = str(method or "").strip().upper()
    req_path = str(path or "").strip().rstrip("/") or "/"
    payload = {} if data is None else data
    if not isinstance(payload, dict):
        raise Fault(400, "请求体须为 JSON 对象")

    state_dir = _resolve_server_state_dir(server)

    if req_path == "/api/tailscale/status":
        if req_method not in {"GET", "POST"}:
            raise Fault(405, "查询 Tailscale 状态仅支持 GET 或 POST")
        status = inspect_tailscale_status(state_dir=state_dir, runner=runner)
        serve_info: dict[str, Any] | None = None
        if status.get("installed") and status.get("running"):
            serve_info = inspect_serve_status(runner=runner)
        allow_funnel = bool(serve_info and serve_info.get("allow_funnel"))
        return {
            "ok": True,
            **status,
            "serve": serve_info,
            "allow_funnel": allow_funnel,
            "funnel_blocked": allow_funnel,
        }

    if req_path == "/api/tailscale/auto-setup":
        if req_method != "POST":
            raise Fault(405, "自动配置 Tailscale Serve 仅支持 POST")
        if state_dir is None:
            raise Fault(500, "中继状态目录未初始化，无法写入 runtime-network.json")
        raw_relay_port = payload.get("relay_port", _resolve_default_relay_port(server))
        raw_mcp_port = payload.get("mcp_port", _resolve_default_mcp_port(server))
        raw_apply = payload.get("apply", True)
        if not isinstance(raw_apply, bool):
            raise Fault(400, "apply 参数须为布尔值")
        try:
            relay_p = _validate_port(raw_relay_port, name="relay_port")
            mcp_p = _validate_port(raw_mcp_port, name="mcp_port")
        except ValueError as exc:
            raise Fault(400, str(exc)) from None

        result = ensure_tailscale_serve(
            state_dir,
            relay_port=relay_p,
            mcp_port=mcp_p,
            apply=raw_apply,
            runner=runner,
        )
        if result.get("ok") and result.get("applied"):
            bus = getattr(server, "event_bus", None)
            if bus is not None and hasattr(bus, "publish"):
                try:
                    bus.publish(
                        "nodes.updated",
                        {
                            "action": "tailscale_auto_setup",
                            "tailscale_fqdn": result.get("tailscale_fqdn", ""),
                            "relay_https_url": result.get("relay_https_url", ""),
                            "mcp_https_url": result.get("mcp_https_url", ""),
                        },
                        owner_only=True,
                    )
                except Exception:
                    pass
        return result

    if req_path == "/api/tailscale/discover-peers":
        if req_method != "POST":
            raise Fault(405, "发现同 Tailnet Avalon 节点仅支持 POST")
        raw_peer_port = payload.get("peer_port", _resolve_default_peer_port(server))
        raw_timeout = payload.get("timeout", 0.8)
        try:
            peer_p = _validate_port(raw_peer_port, name="peer_port")
            if isinstance(raw_timeout, bool):
                raise ValueError("timeout 须为数值")
            timeout_val = max(0.05, min(float(raw_timeout), 3.0))
        except (TypeError, ValueError) as exc:
            raise Fault(400, str(exc)) from None

        peers = discover_tailscale_avalon_peers(
            state_dir,
            peer_port=peer_p,
            timeout=timeout_val,
            runner=runner,
            probe_fn=probe_fn,
        )
        return {
            "ok": True,
            "peer_port": peer_p,
            "count": len(peers),
            "peers": peers,
        }

    raise Fault(404, "找不到该 Tailscale 接口路径")


handle = handle_tailscale_http


__all__ = [
    "DEFAULT_MCP_PORT",
    "DEFAULT_PEER_PORT",
    "DEFAULT_RELAY_PORT",
    "RUNTIME_NETWORK_FILENAME",
    "TAILSCALE_ADMIN_MACHINES_URL",
    "TAILSCALE_CGNAT_NET",
    "TAILSCALE_DOWNLOAD_URL",
    "TAILSCALE_MCP_HTTPS_PORT",
    "TAILSCALE_RELAY_HTTPS_PORT",
    "clear_runtime_trusted_hosts_cache",
    "discover_tailscale_avalon_peers",
    "ensure_tailscale_serve",
    "find_tailscale_cli",
    "handle",
    "handle_tailscale_http",
    "inspect_serve_status",
    "inspect_tailscale_status",
    "is_tailscale_cgnat_ipv4",
    "is_trusted_loopback_proxy_host",
    "is_valid_trusted_fqdn",
    "load_runtime_trusted_hosts",
]
