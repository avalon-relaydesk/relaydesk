#!/usr/bin/env python3
"""Zero-compile native Linux desktop shell for Avalon (GTK 3 + WebKit2 4.1 + AppIndicator3).

Allows running Avalon as a real native desktop application with system tray,
quick status popover, close-to-tray, and native desktop notifications on Linux
hosts before installing C `-dev` headers for the Rust/Tauri v2 build.
"""
from __future__ import annotations

import argparse
import ctypes
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None
import http.client
from http.cookies import SimpleCookie
import json
import math
import os
from pathlib import Path
import platform
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any


def should_disable_webkit_dmabuf(env: dict[str, str] | None = None, plat: str | None = None) -> bool:
    """Return True when WebKit2GTK should disable DMA-BUF to avoid NVIDIA/X11 EGL aborts.

    Users who have rebooted into a matching NVIDIA driver stack can opt in via
    ``AVALON_WEBKIT_DMABUF=1`` (or ``WEBKIT_DISABLE_DMABUF_RENDERER=0``).
    """
    current_plat = sys.platform if plat is None else plat
    if current_plat != "linux":
        return False
    source = os.environ if env is None else env
    opt_in = source.get("AVALON_WEBKIT_DMABUF", "").strip().lower()
    if opt_in in {"1", "true", "yes", "on"}:
        return False
    explicit = source.get("WEBKIT_DISABLE_DMABUF_RENDERER", "").strip().lower()
    if explicit in {"0", "false", "no", "off"}:
        return False
    return True


# Prevent WebKit2GTK 4.1 GBM/EGL aborts on NVIDIA / X11 Linux hosts unless explicitly overridden.
if should_disable_webkit_dmabuf():
    os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
APP_VERSION = "3.5.2"
APP_TITLE = "Avalon"
MAIN_BG_DARK_HEX = "#141418"
MAIN_BG_LIGHT_HEX = "#ecedf2"
MAIN_BG_HEX = MAIN_BG_DARK_HEX
ISLAND_STAGE_W = 520
ISLAND_STAGE_H = 420
ISLAND_WIN_NAME = "avalon-island-win"
ISLAND_DOCK_MODES = frozenset({"top", "left", "right"})
ISLAND_EDGE_SNAP_THRESHOLD = 96
PET_STAGE_W = 280
PET_STAGE_H = 368
PET_WIN_NAME = "avalon-pet-win"
PET_DEFAULT_HIT_RECT = (38, 124, 204, 236)
SHAPED_WIN_NAMES = frozenset(
    {
        ISLAND_WIN_NAME.encode("ascii"),
        PET_WIN_NAME.encode("ascii"),
    }
)
ALLOWED_VIEWS = frozenset(
    {
        "discussion",
        "desk",
        "roundtable",
        "team",
        "allowances",
        "gateway",
        "extensions",
        "library",
        "connections",
        "artifacts",
        "agents",
        "activity",
        "grants",
    }
)

DESKTOP_DIR = Path(__file__).resolve().parent
REPO_ROOT = DESKTOP_DIR.parent
STATE_DIR = REPO_ROOT / ".relay"
SPLASH_INDEX = DESKTOP_DIR / "dist" / "index.html"
LOGO_DIR = REPO_ROOT / "assets" / "brand" / "avalon" / "identity" / "logo"
DESKTOP_TEMPLATE = DESKTOP_DIR / "avalon.desktop.template"
RESIZE_MARGIN = 6


def initial_port() -> int:
    raw = os.environ.get("AVALON_RELAY_PORT", "").strip()
    if raw.isdigit():
        val = int(raw)
        if 1 <= val <= 65535:
            return val
    return DEFAULT_PORT


def sanitize_view(view: str | None) -> str | None:
    if not view:
        return None
    cleaned = view.strip().lower()
    return cleaned if cleaned in ALLOWED_VIEWS else None


def resolve_view(view: str | None) -> str | None:
    """Preserve accepted CLI spellings but route the legacy team view to its successor."""
    name = sanitize_view(view)
    return "grants" if name == "team" else name


def color_scheme_bg_hex(scheme: str | None) -> str:
    cleaned = (scheme or "").strip().lower()
    if cleaned == "light":
        return MAIN_BG_LIGHT_HEX
    return MAIN_BG_DARK_HEX


def sanitize_island_dock(mode: Any) -> str:
    cleaned = str(mode or "").strip().lower()
    return cleaned if cleaned in ISLAND_DOCK_MODES else "top"


def relay_pet_url(port: int) -> str:
    return f"http://{DEFAULT_HOST}:{port}/?pet=1"


def relay_view_url(
    port: int,
    view: str | None = None,
    compact: bool = False,
    island: bool = False,
    pet: bool = False,
    dock: str | None = None,
) -> str:
    base = f"http://{DEFAULT_HOST}:{port}"
    clean = resolve_view(view)
    if pet:
        return relay_pet_url(port)
    if island:
        params = ["island=1"]
        if clean:
            params.append(f"view={clean}")
        if dock is not None:
            params.append(f"dock={sanitize_island_dock(dock)}")
        return f"{base}/?{'&'.join(params)}"
    if clean and compact:
        return f"{base}/?view={clean}&compact=1"
    if clean:
        return f"{base}/?view={clean}"
    if compact:
        return f"{base}/?compact=1"
    return f"{base}/"


def find_chrome_binary() -> str | None:
    """Locate an installed Chromium / Google Chrome executable for hardware-accelerated --app mode."""
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def chrome_app_command(
    port: int = DEFAULT_PORT,
    view: str | None = None,
    chrome_bin: str | None = None,
) -> list[str] | None:
    """Build a safe loopback Chrome --app launcher command (returns None if Chrome is unavailable)."""
    binary = chrome_bin or find_chrome_binary()
    if not binary:
        return None
    target = relay_view_url(port, view, compact=False)
    return [binary, f"--app={target}", "--class=avalon-chrome-app"]


def launch_chrome_app_window(
    port: int = DEFAULT_PORT,
    view: str | None = None,
    chrome_bin: str | None = None,
) -> dict[str, Any]:
    """Launch Avalon in a dedicated hardware-accelerated Chrome --app window."""
    cmd = chrome_app_command(port=port, view=view, chrome_bin=chrome_bin)
    if not cmd:
        return {
            "ok": False,
            "message": "未在本机找到 google-chrome 或 chromium，无法打开 Chrome 硬件加速窗口。",
        }
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return {"ok": False, "message": f"启动 Chrome 窗口失败：{exc}"}
    return {"ok": True, "command": cmd, "message": "已通过 Chrome 硬件加速窗口打开 Avalon。"}


def acquire_single_instance_lock(
    state_dir: Path,
    port: int,
    *,
    replace: bool = False,
) -> tuple[Any | None, int | None]:
    """Acquire a per-port single-instance lock so duplicate Avalon desktop shells cannot pile up.

    Returns ``(lock_handle, existing_pid)``. When ``lock_handle`` is ``None``, another live
    Avalon desktop process already owns ``port`` (and ``existing_pid`` is its PID if known).
    """
    if fcntl is None:
        return None, None
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / f"avalon-desktop-{int(port)}.lock"
    fh = open(lock_path, "a+", encoding="utf-8")

    def _read_pid() -> int | None:
        try:
            fh.seek(0)
            raw = fh.read().strip()
            pid = int(raw.splitlines()[0].strip()) if raw else 0
            return pid if pid > 1 else None
        except Exception:
            return None

    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        existing_pid = _read_pid()
        if replace and existing_pid and existing_pid != os.getpid():
            try:
                os.kill(existing_pid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + 3.0
            acquired = False
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    time.sleep(0.1)
            if not acquired:
                fh.close()
                return None, existing_pid
        else:
            fh.close()
            return None, existing_pid

    try:
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
    except OSError:
        pass
    return fh, None


def should_auto_show_island_on_minimize(
    auto_island_on_minimize: bool,
    island_visible: bool = False,
    quitting: bool = False,
) -> bool:
    """Return True when minimizing/hiding the main window should auto-show the floating Dynamic Island."""
    return bool(auto_island_on_minimize) and not bool(island_visible) and not bool(quitting)


def should_auto_hide_island_on_restore(
    island_visible: bool,
    island_pinned: bool,
    quitting: bool = False,
) -> bool:
    """Return True when restoring the main window should auto-hide an unpinned floating Dynamic Island."""
    return bool(island_visible) and not bool(island_pinned) and not bool(quitting)


def compute_pet_hit_rect(
    x: Any,
    y: Any,
    w: Any,
    h: Any,
    stage_w: int = PET_STAGE_W,
    stage_h: int = PET_STAGE_H,
    pad: int = 10,
) -> tuple[int, int, int, int]:
    """Compute and clamp the padded click-through input rect for the transparent Saber desktop pet."""
    max_w = max(96, int(stage_w))
    max_h = max(96, int(stage_h))
    min_w = min(max_w, 72)
    min_h = min(max_h, 72)

    def _safe_float(raw: Any, fallback: float) -> float:
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return fallback
        if not math.isfinite(val):
            return fallback
        return val

    pad_px = max(0.0, min(40.0, _safe_float(pad, 10.0)))
    default_w = float(min(max_w, 196))
    default_h = float(min(max_h, 224))
    default_x = float((max_w - int(default_w)) // 2)
    default_y = float(max(0, max_h - int(default_h) - 12))

    fx = _safe_float(x, default_x)
    fy = _safe_float(y, default_y)
    fw = max(0.0, _safe_float(w, default_w))
    fh = max(0.0, _safe_float(h, default_h))

    left = max(0, min(max_w - min_w, int(math.floor(fx - pad_px))))
    top = max(0, min(max_h - min_h, int(math.floor(fy - pad_px))))
    right = min(max_w, int(math.ceil(fx + fw + pad_px)))
    bottom = min(max_h, int(math.ceil(fy + fh + pad_px)))

    rw = max(min_w, right - left)
    rh = max(min_h, bottom - top)
    if left + rw > max_w:
        left = max(0, max_w - rw)
    if top + rh > max_h:
        top = max(0, max_h - rh)
    return left, top, rw, rh


def clamp_hit_rect(
    x: Any,
    y: Any,
    w: Any,
    h: Any,
    stage_w: int = ISLAND_STAGE_W,
    stage_h: int = ISLAND_STAGE_H,
) -> tuple[int, int, int, int]:
    """Clamp reported Dynamic Island bounding box safely within the floating stage."""
    max_w = max(80, int(stage_w))
    max_h = max(48, int(stage_h))

    def _safe_int(raw: Any, fallback: int) -> int:
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return fallback
        if not math.isfinite(val):
            return fallback
        return int(round(val))

    rx = max(0, min(max_w - 48, _safe_int(x, (max_w - 280) // 2)))
    ry = max(0, min(max_h - 28, _safe_int(y, 4)))
    rw = max(48, min(max_w - rx, _safe_int(w, 280)))
    rh = max(28, min(max_h - ry, _safe_int(h, 52)))
    return rx, ry, rw, rh


def default_island_layout_path() -> Path:
    """Return `~/.config/avalon/island-layout.json` (honoring `XDG_CONFIG_HOME`)."""
    cfg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(cfg_home) if cfg_home else (Path.home() / ".config")
    return base / "avalon" / "island-layout.json"


def _sanitize_y_ratio(raw: Any, fallback: float = 0.5) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(val):
        return fallback
    return round(max(0.0, min(1.0, val)), 4)


def _extract_workarea(workarea: Any) -> tuple[int, int, int, int]:
    """Extract `(x, y, width, height)` from a Gdk.Rectangle, dict, or 4-tuple."""
    if workarea is None:
        return 0, 0, 1920, 1080
    if isinstance(workarea, dict):
        gx = int(round(float(workarea.get("x", 0))))
        gy = int(round(float(workarea.get("y", 0))))
        gw = max(1, int(round(float(workarea.get("width", 1920)))))
        gh = max(1, int(round(float(workarea.get("height", 1080)))))
        return gx, gy, gw, gh
    if all(hasattr(workarea, attr) for attr in ("x", "y", "width", "height")):
        return (
            int(round(float(workarea.x))),
            int(round(float(workarea.y))),
            max(1, int(round(float(workarea.width)))),
            max(1, int(round(float(workarea.height)))),
        )
    gx, gy, gw, gh = workarea
    return int(round(float(gx))), int(round(float(gy))), max(1, int(round(float(gw)))), max(1, int(round(float(gh))))


def compute_island_snap(
    win_x: int | float,
    win_y: int | float,
    hit_rect: tuple[int, int, int, int] | list[int] | None,
    workarea: Any,
    stage_w: int = ISLAND_STAGE_W,
    stage_h: int = ISLAND_STAGE_H,
) -> dict[str, Any]:
    """Compute edge-dock snap (`top`|`left`|`right`) and clamped target window coordinates."""
    gx, gy, gw, gh = _extract_workarea(workarea)
    sw = max(48, int(stage_w))
    sh = max(28, int(stage_h))
    if hit_rect is not None and len(hit_rect) == 4:
        hx, hy, hw, hh = (
            float(hit_rect[0]),
            float(hit_rect[1]),
            float(hit_rect[2]),
            float(hit_rect[3]),
        )
    else:
        hx, hy, hw, hh = 0.0, 0.0, float(sw), float(sh)

    cx = float(win_x) + hx + hw / 2.0
    cy = float(win_y) + hy + hh / 2.0

    if cx <= gx + ISLAND_EDGE_SNAP_THRESHOLD:
        dock = "left"
    elif cx >= gx + gw - ISLAND_EDGE_SNAP_THRESHOLD:
        dock = "right"
    else:
        dock = "top"

    max_y_span = max(0, gh - sh)
    if dock in {"left", "right"}:
        x = gx if dock == "left" else gx + max(0, gw - sw)
        raw_y = int(round(cy - sh / 2.0))
        y = max(gy, min(gy + max_y_span, raw_y))
        y_ratio = _sanitize_y_ratio((y - gy) / float(max_y_span) if max_y_span > 0 else 0.5, 0.5)
    else:
        x = gx + max(0, (gw - sw) // 2)
        y = gy + 6 if gh > sh + 6 else gy
        y_ratio = _sanitize_y_ratio((y - gy) / float(max_y_span) if max_y_span > 0 else 0.0, 0.0)

    return {
        "dock": dock,
        "x": int(x),
        "y": int(y),
        "y_ratio": y_ratio,
        "cx": round(cx, 2),
        "cy": round(cy, 2),
    }


def compute_island_position(
    dock: str,
    y_ratio: float,
    workarea: Any,
    stage_w: int = ISLAND_STAGE_W,
    stage_h: int = ISLAND_STAGE_H,
) -> tuple[int, int]:
    """Compute clamped screen `(x, y)` for a given dock mode and vertical ratio."""
    gx, gy, gw, gh = _extract_workarea(workarea)
    sw = max(48, int(stage_w))
    sh = max(28, int(stage_h))
    clean_dock = sanitize_island_dock(dock)
    ratio = _sanitize_y_ratio(y_ratio, 0.5)
    if clean_dock == "left":
        max_y_span = max(0, gh - sh)
        return gx, gy + int(round(max_y_span * ratio))
    if clean_dock == "right":
        max_y_span = max(0, gh - sh)
        return gx + max(0, gw - sw), gy + int(round(max_y_span * ratio))
    x = gx + max(0, (gw - sw) // 2)
    y = gy + 6 if gh > sh + 6 else gy
    return x, y


def compute_non_composited_island_size(
    w: Any,
    h: Any,
    dock: str = "top",
    stage_w: int = ISLAND_STAGE_W,
    stage_h: int = ISLAND_STAGE_H,
) -> tuple[int, int]:
    """Compute non-composited fallback window size (min width 48 for side-dock, 210 for top)."""
    clean_dock = sanitize_island_dock(dock)
    min_w = 48 if clean_dock in {"left", "right"} else 210
    try:
        iw = int(round(float(w)))
    except (TypeError, ValueError):
        iw = min_w
    try:
        ih = int(round(float(h)))
    except (TypeError, ValueError):
        ih = 44
    target_w = max(min_w, min(int(stage_w), iw))
    target_h = max(44, min(int(stage_h), ih))
    return target_w, target_h


def load_island_layout(path: Path | str | None = None) -> dict[str, Any]:
    """Load persisted Dynamic Island edge-dock layout with graceful fallback on missing/corrupt files."""
    target = Path(path) if path is not None else default_island_layout_path()
    default = {"dock": "top", "y_ratio": 0.5}
    try:
        if not target.is_file() or target.is_symlink():
            return dict(default)
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(default)
    if not isinstance(parsed, dict):
        return dict(default)
    return {
        "dock": sanitize_island_dock(parsed.get("dock")),
        "y_ratio": _sanitize_y_ratio(parsed.get("y_ratio"), 0.5),
    }


def save_island_layout(path: Path | str | None, layout: dict[str, Any]) -> dict[str, Any]:
    """Atomically save Dynamic Island edge-dock layout with strict `0o600` POSIX permissions."""
    target = Path(path) if path is not None else default_island_layout_path()
    clean = {
        "dock": sanitize_island_dock((layout or {}).get("dock")),
        "y_ratio": _sanitize_y_ratio((layout or {}).get("y_ratio"), 0.5),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(target.parent, 0o700)
        except OSError:
            pass
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.tmp"
    payload = (json.dumps(clean, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
        if os.name == "posix":
            os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return clean


def _has_gi_cairo() -> bool:
    try:
        import gi._gi_cairo  # noqa: F401
        return True
    except Exception:
        return False


class _PyGObjectHead(ctypes.Structure):
    _fields_ = [
        ("ob_refcnt", ctypes.c_ssize_t),
        ("ob_type", ctypes.c_void_p),
        ("obj", ctypes.c_void_p),
    ]


class _CairoRectangleInt(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
    ]


_CTYPES_SHAPE_CACHE: dict[str, Any] | None = None


def _load_ctypes_shape_libs() -> dict[str, Any] | None:
    global _CTYPES_SHAPE_CACHE
    if _CTYPES_SHAPE_CACHE is not None:
        return _CTYPES_SHAPE_CACHE or None
    try:
        libcairo = ctypes.CDLL("libcairo.so.2")
        libgtk = ctypes.CDLL("libgtk-3.so.0")
        libgdk = ctypes.CDLL("libgdk-3.so.0")

        libcairo.cairo_region_create_rectangle.argtypes = [ctypes.POINTER(_CairoRectangleInt)]
        libcairo.cairo_region_create_rectangle.restype = ctypes.c_void_p
        libcairo.cairo_region_destroy.argtypes = [ctypes.c_void_p]
        libcairo.cairo_region_destroy.restype = None

        libgtk.gtk_widget_get_name.argtypes = [ctypes.c_void_p]
        libgtk.gtk_widget_get_name.restype = ctypes.c_char_p
        libgtk.gtk_widget_input_shape_combine_region.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        libgtk.gtk_widget_input_shape_combine_region.restype = None

        libgdk.gdk_window_input_shape_combine_region.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
        ]
        libgdk.gdk_window_input_shape_combine_region.restype = None

        _CTYPES_SHAPE_CACHE = {"cairo": libcairo, "gtk": libgtk, "gdk": libgdk}
        return _CTYPES_SHAPE_CACHE
    except OSError:
        _CTYPES_SHAPE_CACHE = {}
        return None


def _apply_input_shape(
    win: Any,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    expected_name: str | None = None,
) -> bool:
    """Apply an X11/GTK3 input shape mask so desktop clicks outside the island/pet pass through."""
    if win is None:
        return False
    if _has_gi_cairo():
        try:
            import cairo

            region = cairo.Region(cairo.RectangleInt(int(x), int(y), int(w), int(h)))
            win.input_shape_combine_region(region)
            gdk_win = win.get_window()
            if gdk_win is not None:
                gdk_win.input_shape_combine_region(region, 0, 0)
            return True
        except Exception:
            pass

    libs = _load_ctypes_shape_libs()
    if not libs:
        return False
    try:
        widget_ptr = _PyGObjectHead.from_address(id(win)).obj
        if not widget_ptr:
            return False
        # Verify PyGObject pointer integrity against GTK widget name before native call.
        widget_name = libs["gtk"].gtk_widget_get_name(widget_ptr)
        if expected_name is not None:
            if widget_name != expected_name.encode("ascii"):
                return False
        elif widget_name not in SHAPED_WIN_NAMES:
            return False
        rect = _CairoRectangleInt(int(x), int(y), int(w), int(h))
        region_ptr = libs["cairo"].cairo_region_create_rectangle(ctypes.byref(rect))
        if not region_ptr:
            return False
        try:
            libs["gtk"].gtk_widget_input_shape_combine_region(widget_ptr, region_ptr)
            gdk_win = win.get_window()
            if gdk_win is not None:
                gdk_ptr = _PyGObjectHead.from_address(id(gdk_win)).obj
                if gdk_ptr:
                    libs["gdk"].gdk_window_input_shape_combine_region(gdk_ptr, region_ptr, 0, 0)
            return True
        finally:
            libs["cairo"].cairo_region_destroy(region_ptr)
    except Exception:
        return False


def parse_http_status_code(head: str) -> int | None:
    first_line = head.splitlines()[0].strip() if head else ""
    parts = first_line.split()
    if len(parts) >= 2 and parts[0].startswith("HTTP/") and parts[1].isdigit():
        return int(parts[1])
    return None


def probe_relay(port: int = DEFAULT_PORT, timeout: float = 1.5) -> dict[str, Any]:
    url = f"http://{DEFAULT_HOST}:{port}"
    started = time.monotonic()
    try:
        with socket.create_connection((DEFAULT_HOST, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            req = (
                f"GET /api/me HTTP/1.1\r\n"
                f"Host: {DEFAULT_HOST}:{port}\r\n"
                f"Connection: close\r\n"
                f"User-Agent: AvalonNative/{APP_VERSION}\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req)
            raw = sock.recv(1024)
    except OSError:
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "reachable": False,
            "authenticated": False,
            "host": DEFAULT_HOST,
            "port": port,
            "url": url,
            "status_code": None,
            "latency_ms": latency_ms,
            "state": "offline",
            "message": f"本机 Avalon 中继未运行（{DEFAULT_HOST}:{port} 不可达）",
        }

    latency_ms = int((time.monotonic() - started) * 1000)
    code = parse_http_status_code(raw.decode("utf-8", errors="replace"))
    if code == 200:
        return {
            "ok": True,
            "reachable": True,
            "authenticated": True,
            "host": DEFAULT_HOST,
            "port": port,
            "url": url,
            "status_code": 200,
            "latency_ms": latency_ms,
            "state": "online",
            "message": f"本机 Avalon 中继在线（HTTP 200 · {latency_ms} ms）",
        }
    if code in (401, 403):
        return {
            "ok": True,
            "reachable": True,
            "authenticated": False,
            "host": DEFAULT_HOST,
            "port": port,
            "url": url,
            "status_code": code,
            "latency_ms": latency_ms,
            "state": "auth_required",
            "message": f"本机 Avalon 中继在线，等待工作区登录（{latency_ms} ms）",
        }
    if code is not None and 200 <= code < 500:
        return {
            "ok": True,
            "reachable": True,
            "authenticated": False,
            "host": DEFAULT_HOST,
            "port": port,
            "url": url,
            "status_code": code,
            "latency_ms": latency_ms,
            "state": "online",
            "message": f"本机 Avalon 中继已响应（HTTP {code} · {latency_ms} ms）",
        }
    return {
        "ok": False,
        "reachable": True,
        "authenticated": False,
        "host": DEFAULT_HOST,
        "port": port,
        "url": url,
        "status_code": code,
        "latency_ms": latency_ms,
        "state": "degraded",
        "message": f"本机中继返回异常状态（HTTP {code}）" if code else f"端口 {port} 未返回有效 HTTP 响应",
    }


def start_local_relay(port: int = DEFAULT_PORT) -> dict[str, Any]:
    current = probe_relay(port)
    if current["ok"]:
        return {
            "started": True,
            "method": "already-running",
            "port": port,
            "message": current["message"],
        }

    if port == DEFAULT_PORT:
        try:
            proc = subprocess.run(
                ["systemctl", "--user", "start", "relaydesk.service"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=8,
            )
            if proc.returncode == 0:
                return {
                    "started": True,
                    "method": "systemd-user",
                    "port": port,
                    "message": "已通过 systemd --user 启动 relaydesk.service，正在等待就绪…",
                }
        except (OSError, subprocess.SubprocessError):
            pass

    if not (REPO_ROOT / "desk" / "server.py").is_file():
        return {
            "started": False,
            "method": "unavailable",
            "port": port,
            "message": "未找到 desk/server.py，请手动启动 Avalon 中继服务。",
        }

    python_bin = sys.executable
    for candidate in (REPO_ROOT / ".mcp-venv" / "bin" / "python", REPO_ROOT / ".venv" / "bin" / "python"):
        if candidate.is_file():
            python_bin = str(candidate)
            break

    subprocess.Popen(
        [python_bin, "-m", "desk.server", "--host", DEFAULT_HOST, "--port", str(port)],
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {
        "started": True,
        "method": "python-subprocess",
        "port": port,
        "message": f"已拉起本机 Avalon 中继进程（{DEFAULT_HOST}:{port}），正在等待就绪…",
    }


def ensure_local_icon() -> Path | None:
    """GTK can open source artwork directly, even on a read-only installation."""
    neutral = os.environ.get("AVALON_FOSS_BRAND", "").strip().lower() in {"1", "true", "yes", "on"}
    png = LOGO_DIR / "avalon.png"
    if not neutral and png.is_file():
        # Match the web server's lightweight check without requiring Pillow on GTK.
        try:
            if png.resolve() == png.absolute() and 45 <= png.stat().st_size <= 8 * 1024 * 1024:
                with png.open("rb") as source:
                    header = source.read(26)
                    source.seek(-8, os.SEEK_END)
                    trailer = source.read(8)
                if (
                    header[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                    and header[16:24] == struct.pack(">II", 1024, 1024)
                    and header[25:] in (b"\x02", b"\x06")
                    and trailer == b"IEND\xaeB\x60\x82"
                ):
                    return png
        except (OSError, RuntimeError):
            pass
    svg = LOGO_DIR / "avalon-star.svg"
    return svg if not svg.is_symlink() and svg.is_file() else None


def render_desktop_entry(repo_root: Path = REPO_ROOT, icon_path: Path | None = None, python_bin: str = "/usr/bin/python3") -> str:
    template = DESKTOP_TEMPLATE.read_text(encoding="utf-8")
    icon_value = str(icon_path) if icon_path else "applications-internet"
    return (
        template.replace("@REPO_ROOT@", str(repo_root))
        .replace("@ICON_PATH@", icon_value)
        .replace("@PYTHON_BIN@", python_bin)
    )


def install_desktop_entry() -> Path:
    icon_path = ensure_local_icon()
    target_dir = Path.home() / ".local" / "share" / "applications"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "avalon.desktop"
    target.write_text(render_desktop_entry(REPO_ROOT, icon_path, sys.executable), encoding="utf-8")
    target.chmod(0o644)
    return target


def read_local_owner_token(state_dir: Path = STATE_DIR) -> tuple[str | None, str | None]:
    """Read the current OS user's private owner token strictly on local disk (0600, no symlink)."""
    identities_path = Path(state_dir) / "identities.json"
    if not identities_path.is_file() or identities_path.is_symlink():
        return None, None
    try:
        identities = json.loads(identities_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(identities, dict):
        return None, None
    owner_id = next(
        (
            actor
            for actor, meta in identities.items()
            if isinstance(actor, str) and isinstance(meta, dict) and meta.get("role") == "user"
        ),
        None,
    )
    if not owner_id:
        return None, None
    token_path = Path(state_dir) / "tokens" / owner_id
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(token_path, flags)
    except OSError:
        return None, None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, None
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            return None, None
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            token = stream.read(513).strip()
    except OSError:
        return None, None
    if not token or len(token) > 512:
        return None, None
    return owner_id, token


def bootstrap_loopback_session(
    port: int = DEFAULT_PORT,
    state_dir: Path = STATE_DIR,
    timeout: float = 2.0,
) -> dict[str, Any]:
    """Exchange the local OS user's private owner token for an HttpOnly relay_session cookie on 127.0.0.1."""
    owner_id, token = read_local_owner_token(state_dir)
    if not owner_id or not token:
        return {"ok": False, "reason": "no_local_token"}
    body = json.dumps({"token": token}).encode("utf-8")
    conn = http.client.HTTPConnection(DEFAULT_HOST, port, timeout=timeout)
    try:
        conn.request(
            "POST",
            "/api/login",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://{DEFAULT_HOST}:{port}",
                "User-Agent": f"AvalonNative/{APP_VERSION}",
            },
        )
        resp = conn.getresponse()
        raw_body = resp.read(4096)
        set_cookie_headers = resp.headers.get_all("Set-Cookie") or []
    except (OSError, http.client.HTTPException):
        return {"ok": False, "reason": "relay_unreachable"}
    finally:
        conn.close()

    if resp.status != 200:
        return {"ok": False, "reason": f"http_{resp.status}"}

    cookie_value = ""
    max_age = 8 * 60 * 60
    for header in set_cookie_headers:
        parsed = SimpleCookie()
        try:
            parsed.load(header)
        except Exception:
            continue
        if "relay_session" in parsed:
            morsel = parsed["relay_session"]
            cookie_value = morsel.value
            if morsel["max-age"].isdigit():
                max_age = int(morsel["max-age"])
            break

    if not cookie_value:
        return {"ok": False, "reason": "missing_session_cookie"}
    try:
        actor = json.loads(raw_body.decode("utf-8")).get("id", owner_id)
    except (UnicodeError, ValueError):
        actor = owner_id
    return {
        "ok": True,
        "actor": actor,
        "cookie_value": cookie_value,
        "max_age": max_age,
    }


def desktop_info(
    port: int,
    *,
    frameless: bool = True,
    backdrop_blur_supported: bool = True,
    auto_island_on_minimize: bool = True,
) -> dict[str, Any]:
    return {
        "runtime": "gtk3-webkit2-native",
        "os": platform.system().lower(),
        "arch": platform.machine().lower(),
        "version": APP_VERSION,
        "relay_port": port,
        "relay_url": f"http://{DEFAULT_HOST}:{port}",
        "frameless": bool(frameless),
        "theme": "sanctuary-dark",
        "island_supported": True,
        "pet_supported": True,
        "minimize_to_island": bool(auto_island_on_minimize),
        "backdrop_blur_supported": bool(backdrop_blur_supported),
    }


def _load_indicator_module():
    import gi

    for namespace in ("AyatanaAppIndicator3", "AppIndicator3"):
        try:
            gi.require_version(namespace, "0.1")
            module = __import__("gi.repository", fromlist=[namespace])
            return getattr(module, namespace), namespace
        except (ValueError, ImportError):
            continue
    return None, None


class AvalonNativeApp:
    """GTK 3 + WebKit2 4.1 native window and system tray controller."""

    def __init__(
        self,
        port: int,
        initial_view: str | None = None,
        start_minimized: bool = False,
        *,
        frameless: bool = True,
        auto_login: bool = True,
        island_only: bool = False,
        pet_only: bool = False,
        auto_island_on_minimize: bool = True,
        state_dir: Path = STATE_DIR,
    ) -> None:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("WebKit2", "4.1")
        gi.require_version("Soup", "3.0")
        from gi.repository import Gdk, GLib, Gtk, Soup, WebKit2

        self.Gtk = Gtk
        self.Gdk = Gdk
        self.GLib = GLib
        self.Soup = Soup
        self.WebKit2 = WebKit2

        gtk_settings = Gtk.Settings.get_default()
        if gtk_settings is not None:
            try:
                gtk_settings.set_property("gtk-application-prefer-dark-theme", True)
            except Exception:
                pass

        self.port = port
        self.initial_view = sanitize_view(initial_view)
        self.start_minimized = bool(start_minimized)
        self.island_only = bool(island_only)
        self.pet_only = bool(pet_only)
        self.auto_island_on_minimize = bool(auto_island_on_minimize)
        self.frameless = bool(frameless)
        self.auto_login = bool(auto_login)
        self.state_dir = Path(state_dir)
        self.quitting = False
        self._color_scheme = "dark"
        self._main_iconified = bool(start_minimized)
        self._session_bootstrapped = False
        self._island_composited = False
        self._island_loaded = False
        self._island_pinned = bool(island_only)
        self._island_hit_rect = (110, 4, 300, 52)
        self._island_layout_path = default_island_layout_path()
        loaded_island_layout = load_island_layout(self._island_layout_path)
        self._island_dock = loaded_island_layout["dock"]
        self._island_y_ratio = loaded_island_layout["y_ratio"]
        self._island_dragging = False
        self._island_snapping = False
        self._island_snap_timer_id: int | None = None
        self._island_drag_started_at = 0.0
        self._pet_composited = False
        self._pet_loaded = False
        self._pet_user_moved = False
        self._pet_saved_pos: tuple[int, int] | None = None
        self._pet_hit_rect = PET_DEFAULT_HIT_RECT
        self.icon_path = ensure_local_icon()
        self.notify_mod = self._init_notify()

        self.web_context = self._build_web_context()
        self.main_window, self.main_view = self._build_main_window()
        self.quick_window, self.quick_view = self._build_quick_panel()
        self.island_window, self.island_view = self._build_island_window()
        self.pet_window, self.pet_view = self._build_pet_window()
        self._bind_load_visibility_sync(self.main_window, self.main_view, check_iconified=True)
        self._bind_load_visibility_sync(self.quick_window, self.quick_view)
        self._bind_load_visibility_sync(self.island_window, self.island_view, sync_island_dock=True)
        self._bind_load_visibility_sync(self.pet_window, self.pet_view)
        self.indicator = self._build_tray()

        if self.island_only or self.pet_only:
            if self.island_only:
                self.show_island(auto=False)
            if self.pet_only:
                self.show_pet_window()
        else:
            self._load_target(self.main_view, self.initial_view, compact=False)
            if not self.start_minimized:
                self.main_window.show_all()

    def _init_notify(self):
        try:
            import gi

            gi.require_version("Notify", "0.7")
            from gi.repository import Notify

            Notify.init("Avalon")
            return Notify
        except Exception:
            return None

    def send_notification(self, title: str, body: str) -> None:
        clean_title = (title or "Avalon").strip()[:120]
        clean_body = (body or "").strip()[:360]
        if self.notify_mod is not None:
            try:
                note = self.notify_mod.Notification.new(
                    clean_title,
                    clean_body,
                    str(self.icon_path) if self.icon_path else None,
                )
                note.show()
                return
            except Exception:
                pass
        try:
            subprocess.Popen(
                ["notify-send", clean_title, clean_body],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    def _build_web_context(self):
        data_root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "avalon-desktop"
        cache_root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "avalon-desktop"
        data_root.mkdir(parents=True, exist_ok=True)
        cache_root.mkdir(parents=True, exist_ok=True)

        manager = self.WebKit2.WebsiteDataManager(
            base_data_directory=str(data_root / "webkit-data"),
            base_cache_directory=str(cache_root / "webkit-cache"),
        )
        return self.WebKit2.WebContext.new_with_website_data_manager(manager)

    def _detect_backdrop_blur_supported(self) -> bool:
        disabled = os.environ.get("WEBKIT_DISABLE_DMABUF_RENDERER", "").strip().lower()
        if disabled not in ("", "0", "false", "no", "off"):
            return False
        try:
            probe_settings = self.WebKit2.Settings()
            policy = probe_settings.get_hardware_acceleration_policy()
            return policy != self.WebKit2.HardwareAccelerationPolicy.NEVER
        except Exception:
            return True

    @staticmethod
    def _notify_view_visible(webview: Any, visible: bool) -> None:
        """Notify a WebView page of native GTK window visibility to pause/resume canvases & timers."""
        if webview is None or not hasattr(webview, "evaluate_javascript"):
            return
        flag = "true" if visible else "false"
        script = f"window.__avalonSetWindowVisible && window.__avalonSetWindowVisible({flag});"
        try:
            webview.evaluate_javascript(script, -1, None, None, None, None, None)
        except Exception:
            pass

    def _bind_load_visibility_sync(
        self,
        window: Any,
        webview: Any,
        *,
        check_iconified: bool = False,
        sync_island_dock: bool = False,
    ) -> None:
        """Re-sync window visibility once a WebView finishes loading (covers --minimized & late loads)."""
        finished = getattr(self.WebKit2.LoadEvent, "FINISHED", None)
        if finished is None or not hasattr(webview, "connect"):
            return

        def _on_load_changed(_view, load_event) -> None:
            if load_event != finished:
                return
            shown = bool(window.get_visible()) and (not self._main_iconified if check_iconified else True)
            self._notify_view_visible(webview, shown)
            if sync_island_dock:
                self._notify_island_dock(self._island_dock)

        webview.connect("load-changed", _on_load_changed)

    def _build_webview(self, *, frameless: bool = False, transparent: bool = False):
        ucm = self.WebKit2.UserContentManager()
        backdrop_blur = self._detect_backdrop_blur_supported()
        info_payload = desktop_info(
            self.port,
            frameless=frameless,
            backdrop_blur_supported=backdrop_blur,
            auto_island_on_minimize=self.auto_island_on_minimize,
        )
        info_payload["neutral_icon"] = not self.icon_path or self.icon_path.suffix != ".png"
        bridge_js = (
            "window.__AVALON_NATIVE__ = Object.freeze({"
            f"info: {json.dumps(info_payload)},"
            "focusMain: function(){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'focus_main'}); },"
            "openView: function(view){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'open_view', view: String(view || '')}); },"
            "summonDesktopPet: function(){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'toggle_pet'}); },"
            "toggleDesktopIsland: function(){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'toggle_island'}); },"
            "setIslandHitRect: function(x, y, w, h){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage("
            "{action:'island_hit_rect', x: Number(x)||0, y: Number(y)||0, w: Number(w)||0, h: Number(h)||0}); },"
            "islandStartDrag: function(){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'island_start_drag'}); },"
            "setIslandDock: function(mode){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'island_set_dock', dock: String(mode || 'top')}); },"
            "resetIslandPosition: function(){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'island_reset_position'}); },"
            "setPetHitRect: function(x, y, w, h){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage("
            "{action:'pet_hit_rect', x: Number(x)||0, y: Number(y)||0, w: Number(w)||0, h: Number(h)||0}); },"
            "petStartDrag: function(){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'pet_start_drag'}); },"
            "setColorScheme: function(scheme){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'color_scheme', scheme: String(scheme || '')}); },"
            "windowAction: function(act){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'win_' + String(act || '')}); },"
            "quitApp: function(){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'quit_app'}); },"
            "showIslandMenu: function(x, y){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'show_island_menu', x: Number(x)||0, y: Number(y)||0}); },"
            "copyText: function(text){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'copy_text', text: String(text == null ? '' : text)}); "
            "return Promise.resolve(true); },"
            "startRelay: function(){ window.webkit && window.webkit.messageHandlers && "
            "window.webkit.messageHandlers.avalon && window.webkit.messageHandlers.avalon.postMessage({action:'start_relay'}); "
            "return Promise.resolve({started:true, message:'已向本机桌面壳发送启动请求…'}); }"
            "});"
        )
        script = self.WebKit2.UserScript(
            bridge_js,
            self.WebKit2.UserContentInjectedFrames.TOP_FRAME,
            self.WebKit2.UserScriptInjectionTime.START,
            None,
            None,
        )
        ucm.add_script(script)
        ucm.register_script_message_handler("avalon")
        ucm.connect("script-message-received::avalon", self._on_js_message)

        webview = self.WebKit2.WebView(
            web_context=self.web_context,
            user_content_manager=ucm,
        )
        settings = webview.get_settings()
        settings.set_enable_developer_extras(False)
        settings.set_javascript_can_access_clipboard(False)
        settings.set_enable_smooth_scrolling(True)

        bg = self.Gdk.RGBA()
        if transparent:
            bg.red = 0.0
            bg.green = 0.0
            bg.blue = 0.0
            bg.alpha = 0.0
        else:
            bg.parse(MAIN_BG_HEX)
        webview.set_background_color(bg)
        return webview

    @staticmethod
    def _js_prop_str(val: Any, key: str) -> str:
        try:
            if not val or not val.is_object():
                return ""
            prop = val.object_get_property(key)
            if prop is None or prop.is_undefined() or prop.is_null():
                return ""
            return prop.to_string() if prop.is_string() else ""
        except Exception:
            return ""

    @staticmethod
    def _js_prop_num(val: Any, key: str, default: float = 0.0) -> float:
        try:
            if not val or not val.is_object():
                return default
            prop = val.object_get_property(key)
            if prop is None or prop.is_undefined() or prop.is_null():
                return default
            if prop.is_number():
                return float(prop.to_double())
            return default
        except Exception:
            return default

    def _on_js_message(self, _ucm, js_result) -> None:
        try:
            val = js_result.get_js_value()
        except Exception:
            return
        action = self._js_prop_str(val, "action")
        if not action:
            return

        if action == "focus_main":
            self.open_main(None)
        elif action == "open_view":
            self.open_main(sanitize_view(self._js_prop_str(val, "view")))
        elif action == "toggle_pet":
            self.toggle_pet_window()
        elif action == "toggle_island":
            self.toggle_island_window()
        elif action == "island_hit_rect":
            rx, ry, rw, rh = clamp_hit_rect(
                self._js_prop_num(val, "x", 110.0),
                self._js_prop_num(val, "y", 4.0),
                self._js_prop_num(val, "w", 300.0),
                self._js_prop_num(val, "h", 52.0),
            )
            self._apply_island_hit_rect(rx, ry, rw, rh)
        elif action == "island_start_drag":
            self._start_island_drag()
        elif action == "island_set_dock":
            self.set_island_dock(sanitize_island_dock(self._js_prop_str(val, "dock")))
        elif action == "island_reset_position":
            self.reset_island_position()
        elif action == "pet_hit_rect":
            rx, ry, rw, rh = compute_pet_hit_rect(
                self._js_prop_num(val, "x", float(PET_DEFAULT_HIT_RECT[0])),
                self._js_prop_num(val, "y", float(PET_DEFAULT_HIT_RECT[1])),
                self._js_prop_num(val, "w", float(PET_DEFAULT_HIT_RECT[2])),
                self._js_prop_num(val, "h", float(PET_DEFAULT_HIT_RECT[3])),
            )
            self._apply_pet_hit_rect(rx, ry, rw, rh)
        elif action == "pet_start_drag":
            display = self.Gdk.Display.get_default()
            seat = display.get_default_seat() if display is not None else None
            pointer = seat.get_pointer() if seat is not None else None
            if pointer is not None and self.pet_window.get_visible():
                _screen, x_root, y_root = pointer.get_position()
                self._pet_user_moved = True
                self.pet_window.begin_move_drag(
                    1, int(x_root), int(y_root), self.Gtk.get_current_event_time()
                )
        elif action == "color_scheme":
            self._apply_color_scheme(self._js_prop_str(val, "scheme"))
        elif action == "copy_text":
            self._copy_text_to_clipboard(self._js_prop_str(val, "text"))
        elif action == "start_relay":
            threading.Thread(target=self._start_relay_async, daemon=True).start()
        elif action == "win_minimize":
            self.main_window.iconify()
        elif action == "win_toggle_maximize":
            gdk_win = self.main_window.get_window()
            if gdk_win is not None and (gdk_win.get_state() & self.Gdk.WindowState.MAXIMIZED):
                self.main_window.unmaximize()
            else:
                self.main_window.maximize()
        elif action == "win_close":
            self._on_main_delete(self.main_window, None)
        elif action in {"win_quit", "quit_app"}:
            self.quit_app()
        elif action == "show_island_menu":
            self._popup_island_menu()
        elif action == "win_start_drag":
            display = self.Gdk.Display.get_default()
            seat = display.get_default_seat() if display is not None else None
            pointer = seat.get_pointer() if seat is not None else None
            if pointer is not None:
                _screen, x_root, y_root = pointer.get_position()
                self.main_window.begin_move_drag(1, int(x_root), int(y_root), self.Gtk.get_current_event_time())

    def _copy_text_to_clipboard(self, text: str) -> None:
        """Write-only host clipboard bridge (WebKit clipboard JS access stays disabled)."""
        if not text:
            return
        bounded = text[:512 * 1024]
        try:
            clipboard = self.Gtk.Clipboard.get(self.Gdk.SELECTION_CLIPBOARD)
            if clipboard is not None:
                clipboard.set_text(bounded, -1)
                clipboard.store()
        except Exception:
            pass

    def _apply_color_scheme(self, scheme: str) -> None:
        bg_hex = color_scheme_bg_hex(scheme)
        self._color_scheme = "light" if bg_hex == MAIN_BG_LIGHT_HEX else "dark"
        bg = self.Gdk.RGBA()
        if bg.parse(bg_hex):
            self.main_view.set_background_color(bg)
            self.quick_view.set_background_color(bg)
            if not self._island_composited:
                self.island_view.set_background_color(bg)
            if not self._pet_composited:
                self.pet_view.set_background_color(bg)
        gtk_settings = self.Gtk.Settings.get_default()
        if gtk_settings is not None:
            try:
                gtk_settings.set_property("gtk-application-prefer-dark-theme", self._color_scheme != "light")
            except Exception:
                pass

    def _start_relay_async(self) -> None:
        res = start_local_relay(self.port)
        self.GLib.idle_add(self.send_notification, "Avalon 本机中继", res.get("message", ""))

    def _detect_resize_edge(self, x: float, y: float, width: int, height: int):
        m = RESIZE_MARGIN
        left = x <= m
        right = x >= width - m
        top = y <= m
        bottom = y >= height - m
        edge = self.Gdk.WindowEdge
        if top and left:
            return edge.NORTH_WEST
        if top and right:
            return edge.NORTH_EAST
        if bottom and left:
            return edge.SOUTH_WEST
        if bottom and right:
            return edge.SOUTH_EAST
        if left:
            return edge.WEST
        if right:
            return edge.EAST
        if top:
            return edge.NORTH
        if bottom:
            return edge.SOUTH
        return None

    def _on_main_button_press(self, widget, event) -> bool:
        if not self.frameless or event.button != 1:
            return False
        gdk_win = self.main_window.get_window()
        if gdk_win is not None and (gdk_win.get_state() & self.Gdk.WindowState.MAXIMIZED):
            return False
        alloc = self.main_window.get_allocation()
        edge = self._detect_resize_edge(event.x, event.y, alloc.width, alloc.height)
        if edge is not None:
            self.main_window.begin_resize_drag(edge, event.button, int(event.x_root), int(event.y_root), event.time)
            return True
        return False

    def _build_main_window(self):
        win = self.Gtk.Window(title=APP_TITLE)
        win.set_default_size(1380, 880)
        win.set_size_request(960, 640)
        win.set_position(self.Gtk.WindowPosition.CENTER)
        win.set_wmclass("avalon-desktop", "Avalon")
        win.set_decorated(not self.frameless)
        if self.icon_path and self.icon_path.is_file():
            try:
                win.set_icon_from_file(str(self.icon_path))
            except Exception:
                pass

        view = self._build_webview(frameless=self.frameless)
        if self.frameless:
            view.add_events(self.Gdk.EventMask.BUTTON_PRESS_MASK)
            view.connect("button-press-event", self._on_main_button_press)
        win.add(view)
        win.connect("delete-event", self._on_main_delete)
        win.connect("window-state-event", self._on_main_window_state)
        return win, view

    def _on_main_window_state(self, _win, event) -> bool:
        if self.quitting:
            return False
        iconified_flag = self.Gdk.WindowState.ICONIFIED
        if not (event.changed_mask & iconified_flag):
            return False
        is_iconified = bool(event.new_window_state & iconified_flag)
        self._main_iconified = is_iconified
        if is_iconified:
            self._notify_view_visible(self.main_view, False)
            if should_auto_show_island_on_minimize(
                auto_island_on_minimize=self.auto_island_on_minimize,
                island_visible=self.island_window.get_visible(),
                quitting=self.quitting,
            ):
                self.show_island(auto=True)
        else:
            self._notify_view_visible(self.main_view, bool(self.main_window.get_visible()))
            if should_auto_hide_island_on_restore(
                island_visible=self.island_window.get_visible(),
                island_pinned=self._island_pinned,
                quitting=self.quitting,
            ):
                self._notify_view_visible(self.island_view, False)
                self.island_window.hide()
        return False

    def _build_quick_panel(self):
        win = self.Gtk.Window(title="Avalon · 快捷状态浮窗")
        win.set_default_size(420, 620)
        win.set_size_request(360, 480)
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_keep_above(True)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        if self.icon_path and self.icon_path.is_file():
            try:
                win.set_icon_from_file(str(self.icon_path))
            except Exception:
                pass

        view = self._build_webview(frameless=False)
        win.add(view)
        win.connect("delete-event", self._on_quick_delete)
        win.connect("focus-out-event", self._on_quick_focus_out)
        win.connect("key-press-event", self._on_quick_key_press)
        return win, view

    def _build_island_window(self):
        win = self.Gtk.Window(title="Avalon · 灵动岛")
        win.set_name(ISLAND_WIN_NAME)
        win.set_wmclass("avalon-island", "Avalon")
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_keep_above(True)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.set_accept_focus(True)
        try:
            win.set_type_hint(self.Gdk.WindowTypeHint.UTILITY)
        except Exception:
            pass
        if self.icon_path and self.icon_path.is_file():
            try:
                win.set_icon_from_file(str(self.icon_path))
            except Exception:
                pass

        screen = win.get_screen()
        rgba_visual = screen.get_rgba_visual() if screen is not None else None
        self._island_composited = bool(
            screen is not None and screen.is_composited() and rgba_visual is not None
        )

        if self._island_composited:
            win.set_visual(rgba_visual)
            win.set_app_paintable(True)
            win.set_default_size(ISLAND_STAGE_W, ISLAND_STAGE_H)
            win.set_size_request(ISLAND_STAGE_W, ISLAND_STAGE_H)
            provider = self.Gtk.CssProvider()
            provider.load_from_data(
                b"window#avalon-island-win { background-color: transparent; background-image: none; }"
            )
            win.get_style_context().add_provider(
                provider, self.Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
            view = self._build_webview(frameless=False, transparent=True)
        else:
            win.set_default_size(320, 56)
            view = self._build_webview(frameless=False, transparent=False)

        view.connect("context-menu", self._on_island_context_menu)
        win.add(view)
        win.connect("delete-event", self._on_island_delete)
        win.connect("realize", self._on_island_realize)
        win.connect("map", self._on_island_realize)
        win.connect("configure-event", self._on_island_configure)
        return win, view

    def _popup_island_menu(self, event: Any = None) -> None:
        menu = self.Gtk.Menu()

        def add_item(label: str, callback) -> None:
            item = self.Gtk.MenuItem(label=label)
            item.connect("activate", callback)
            menu.append(item)

        add_item("打开 Avalon 主窗口", lambda _w: self.open_main(None))
        add_item("订阅额度总览", lambda _w: self.open_main("allowances"))
        add_item("圆桌与交接", lambda _w: self.open_main("roundtable"))
        add_item("成员授权", lambda _w: self.open_main("grants"))
        add_item("互联状态", lambda _w: self.open_main("connections"))
        menu.append(self.Gtk.SeparatorMenuItem())
        add_item("顶部停靠", lambda _w: self.set_island_dock("top"))
        add_item("左侧停靠", lambda _w: self.set_island_dock("left"))
        add_item("右侧停靠", lambda _w: self.set_island_dock("right"))
        add_item("重置回顶部居中", lambda _w: self.reset_island_position())
        menu.append(self.Gtk.SeparatorMenuItem())
        if self.island_window.get_visible():
            add_item("隐藏悬浮灵动岛", lambda _w: self.toggle_island_window())
        else:
            add_item("显示悬浮灵动岛", lambda _w: self.show_island(auto=False))
        if self.pet_window.get_visible():
            add_item("收起 Saber 桌宠", lambda _w: self.hide_pet_window())
        menu.append(self.Gtk.SeparatorMenuItem())
        add_item("退出 Avalon", lambda _w: self.quit_app())
        menu.show_all()
        self._island_popup_menu = menu
        if hasattr(menu, "popup_at_pointer"):
            menu.popup_at_pointer(event)
        else:
            menu.popup(None, None, None, None, 3, self.Gtk.get_current_event_time())

    def _on_island_context_menu(self, _webview, _context_menu, event, _hit_test) -> bool:
        self._popup_island_menu(event)
        return True

    def _cancel_island_snap_timer(self) -> None:
        if self._island_snap_timer_id is not None:
            try:
                self.GLib.source_remove(self._island_snap_timer_id)
            except Exception:
                pass
            self._island_snap_timer_id = None

    def _is_primary_pointer_pressed(self) -> bool:
        try:
            display = self.Gdk.Display.get_default()
            seat = display.get_default_seat() if display is not None else None
            pointer = seat.get_pointer() if seat is not None else None
            gdk_win = self.island_window.get_window() if self.island_window is not None else None
            if pointer is not None and gdk_win is not None:
                _win, _x, _y, mask = gdk_win.get_device_position(pointer)
                return bool(mask & self.Gdk.ModifierType.BUTTON1_MASK)
        except Exception:
            pass
        return False

    def _start_island_drag(self) -> None:
        display = self.Gdk.Display.get_default()
        seat = display.get_default_seat() if display is not None else None
        pointer = seat.get_pointer() if seat is not None else None
        if pointer is not None and self.island_window.get_visible():
            _screen, x_root, y_root = pointer.get_position()
            self._cancel_island_snap_timer()
            self._island_dragging = True
            self._island_drag_started_at = time.monotonic()
            self.island_window.begin_move_drag(
                1, int(x_root), int(y_root), self.Gtk.get_current_event_time()
            )

    def _on_island_configure(self, _win, _event) -> bool:
        if not self._island_dragging or self._island_snapping:
            return False
        self._cancel_island_snap_timer()
        self._island_snap_timer_id = self.GLib.timeout_add(180, self._on_island_snap_timeout)
        return False

    def _on_island_snap_timeout(self) -> bool:
        self._island_snap_timer_id = None
        if not self._island_dragging:
            return False
        if self._is_primary_pointer_pressed() and (time.monotonic() - self._island_drag_started_at) < 15.0:
            self._island_snap_timer_id = self.GLib.timeout_add(120, self._on_island_snap_timeout)
            return False
        self._snap_island_to_nearest_edge()
        return False

    def _get_island_workarea(self, *, use_primary: bool = False):
        display = self.Gdk.Display.get_default()
        if display is None:
            return None
        monitor = None
        if not use_primary and self.island_window is not None:
            try:
                gdk_win = self.island_window.get_window()
                if gdk_win is not None and hasattr(display, "get_monitor_at_window"):
                    monitor = display.get_monitor_at_window(gdk_win)
            except Exception:
                monitor = None
        if monitor is None:
            monitor = display.get_primary_monitor() or display.get_monitor(0)
        if monitor is None:
            return None
        return monitor.get_workarea()

    def _notify_island_dock(self, dock: str) -> None:
        if self.island_view is None or not hasattr(self.island_view, "evaluate_javascript"):
            return
        clean = sanitize_island_dock(dock)
        script = f"window.__avalonSetIslandDock && window.__avalonSetIslandDock({json.dumps(clean)});"
        try:
            self.island_view.evaluate_javascript(script, -1, None, None, None, None, None)
        except Exception:
            pass

    def _persist_island_layout(self) -> None:
        try:
            save_island_layout(
                self._island_layout_path,
                {"dock": self._island_dock, "y_ratio": self._island_y_ratio},
            )
        except OSError:
            pass

    def _snap_island_to_nearest_edge(self) -> None:
        self._island_dragging = False
        workarea = self._get_island_workarea()
        if workarea is None:
            return
        try:
            win_x, win_y = self.island_window.get_position()
            alloc = self.island_window.get_allocation()
            stage_w = alloc.width if alloc.width >= 48 else ISLAND_STAGE_W
            stage_h = alloc.height if alloc.height >= 28 else ISLAND_STAGE_H
        except Exception:
            return
        snap = compute_island_snap(
            win_x,
            win_y,
            self._island_hit_rect,
            workarea,
            stage_w=stage_w,
            stage_h=stage_h,
        )
        self._island_dock = snap["dock"]
        if snap["dock"] in {"left", "right"}:
            self._island_y_ratio = snap["y_ratio"]
        self._island_snapping = True
        try:
            self.island_window.move(snap["x"], snap["y"])
        finally:
            self._island_snapping = False
        self._persist_island_layout()
        self._notify_island_dock(self._island_dock)

    def set_island_dock(self, dock: str, *, show: bool = False) -> None:
        clean = sanitize_island_dock(dock)
        self._cancel_island_snap_timer()
        self._island_dragging = False
        self._island_dock = clean
        self._persist_island_layout()
        if show and not self.island_window.get_visible():
            self.show_island(auto=False)
            return
        stage_w = ISLAND_STAGE_W
        stage_h = ISLAND_STAGE_H
        if not self._island_composited:
            try:
                alloc = self.island_window.get_allocation()
                stage_w = max(48, alloc.width) if alloc.width >= 48 else 320
                stage_h = max(44, alloc.height) if alloc.height >= 44 else 56
            except Exception:
                stage_w, stage_h = 320, 56
        self._position_island_window(stage_w, stage_h)
        self._notify_island_dock(clean)

    def reset_island_position(self) -> None:
        self._cancel_island_snap_timer()
        self._island_dragging = False
        self._island_dock = "top"
        self._island_y_ratio = 0.5
        self._persist_island_layout()
        stage_w = ISLAND_STAGE_W if self._island_composited else 320
        stage_h = ISLAND_STAGE_H if self._island_composited else 56
        self._position_island_window(stage_w, stage_h, use_primary=True)
        self._notify_island_dock("top")

    def _reapply_island_input_shape(self) -> bool:
        if self._island_composited and self.island_window.get_realized():
            rx, ry, rw, rh = self._island_hit_rect
            _apply_input_shape(self.island_window, rx, ry, rw, rh, expected_name=ISLAND_WIN_NAME)
        return False

    def _on_island_realize(self, _win) -> None:
        self._reapply_island_input_shape()

    def _on_island_delete(self, _window, _event) -> bool:
        if not self.quitting and (
            self.indicator is not None
            or self.main_window.get_visible()
            or self.pet_window.get_visible()
        ):
            self._island_pinned = False
            self._notify_view_visible(self.island_view, False)
            self.island_window.hide()
            return True
        self.quit_app()
        return False

    def _position_island_window(
        self,
        width: int = ISLAND_STAGE_W,
        height: int = ISLAND_STAGE_H,
        *,
        use_primary: bool = False,
    ) -> None:
        workarea = self._get_island_workarea(use_primary=use_primary)
        if workarea is None:
            return
        x, y = compute_island_position(
            self._island_dock,
            self._island_y_ratio,
            workarea,
            stage_w=width,
            stage_h=height,
        )
        self._island_snapping = True
        try:
            self.island_window.move(x, y)
        finally:
            self._island_snapping = False

    def _apply_island_hit_rect(self, x: int, y: int, w: int, h: int) -> None:
        self._island_hit_rect = (x, y, w, h)
        if self._island_composited:
            _apply_input_shape(self.island_window, x, y, w, h, expected_name=ISLAND_WIN_NAME)
        elif self.island_window.get_visible():
            target_w, target_h = compute_non_composited_island_size(w, h, self._island_dock)
            self.island_window.resize(target_w, target_h)
            if not self._island_dragging:
                self._position_island_window(target_w, target_h)

    def show_island(self, *, auto: bool = False) -> None:
        if not auto:
            self._island_pinned = True
        if not self._island_loaded:
            self._island_loaded = True
            self._load_target(self.island_view, None, compact=False, island=True)
        self._position_island_window(
            ISLAND_STAGE_W if self._island_composited else 320,
            ISLAND_STAGE_H if self._island_composited else 56,
        )
        self.island_window.show_all()
        self._notify_view_visible(self.island_view, True)
        self._notify_island_dock(self._island_dock)
        if self._island_composited:
            self._reapply_island_input_shape()
            self.GLib.idle_add(self._reapply_island_input_shape)

    def show_island_window(self) -> None:
        self.show_island(auto=False)

    def toggle_island_window(self) -> None:
        if self.island_window.get_visible():
            self._island_pinned = False
            self._notify_view_visible(self.island_view, False)
            self.island_window.hide()
            return
        self.show_island(auto=False)

    def _build_pet_window(self):
        win = self.Gtk.Window(title="Avalon · Saber 桌面宠物")
        win.set_name(PET_WIN_NAME)
        win.set_wmclass("avalon-pet", "Avalon")
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_keep_above(True)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.set_accept_focus(True)
        try:
            win.set_type_hint(self.Gdk.WindowTypeHint.UTILITY)
        except Exception:
            pass
        if self.icon_path and self.icon_path.is_file():
            try:
                win.set_icon_from_file(str(self.icon_path))
            except Exception:
                pass

        screen = win.get_screen()
        rgba_visual = screen.get_rgba_visual() if screen is not None else None
        self._pet_composited = bool(
            screen is not None and screen.is_composited() and rgba_visual is not None
        )

        win.set_default_size(PET_STAGE_W, PET_STAGE_H)
        win.set_size_request(PET_STAGE_W, PET_STAGE_H)
        if self._pet_composited:
            win.set_visual(rgba_visual)
            win.set_app_paintable(True)
            provider = self.Gtk.CssProvider()
            provider.load_from_data(
                b"window#avalon-pet-win { background-color: transparent; background-image: none; }"
            )
            win.get_style_context().add_provider(
                provider, self.Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
            view = self._build_webview(frameless=False, transparent=True)
        else:
            view = self._build_webview(frameless=False, transparent=False)

        view.connect("context-menu", self._on_island_context_menu)
        win.add(view)
        win.connect("delete-event", self._on_pet_delete)
        win.connect("realize", self._on_pet_realize)
        win.connect("map", self._on_pet_realize)
        return win, view

    def _reapply_pet_input_shape(self) -> bool:
        if self._pet_composited and self.pet_window.get_realized():
            rx, ry, rw, rh = self._pet_hit_rect
            _apply_input_shape(self.pet_window, rx, ry, rw, rh, expected_name=PET_WIN_NAME)
        return False

    def _on_pet_realize(self, _win) -> None:
        self._reapply_pet_input_shape()

    def _on_pet_delete(self, _window, _event) -> bool:
        if not self.quitting and (
            self.indicator is not None
            or self.main_window.get_visible()
            or self.island_window.get_visible()
        ):
            self.hide_pet_window()
            return True
        self.quit_app()
        return False

    def _position_pet_window(self, width: int = PET_STAGE_W, height: int = PET_STAGE_H) -> None:
        display = self.Gdk.Display.get_default()
        if display is None:
            return
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        if monitor is None:
            return
        geom = monitor.get_workarea()
        x = max(geom.x, geom.x + geom.width - width - 24)
        y = max(geom.y, geom.y + geom.height - height - 28)
        self.pet_window.move(x, y)

    def _apply_pet_hit_rect(self, x: int, y: int, w: int, h: int) -> None:
        self._pet_hit_rect = (x, y, w, h)
        if self._pet_composited:
            _apply_input_shape(self.pet_window, x, y, w, h, expected_name=PET_WIN_NAME)

    def show_pet_window(self) -> None:
        if not self._pet_loaded:
            self._pet_loaded = True
            self._load_target(self.pet_view, None, compact=False, pet=True)
        if self._pet_user_moved and self._pet_saved_pos is not None:
            self.pet_window.move(self._pet_saved_pos[0], self._pet_saved_pos[1])
        else:
            self._position_pet_window(PET_STAGE_W, PET_STAGE_H)
        self.pet_window.show_all()
        self._notify_view_visible(self.pet_view, True)
        if self._pet_composited:
            self._reapply_pet_input_shape()
            self.GLib.idle_add(self._reapply_pet_input_shape)

    def hide_pet_window(self) -> None:
        if self._pet_user_moved and self.pet_window.get_visible():
            try:
                pos = self.pet_window.get_position()
                self._pet_saved_pos = (int(pos[0]), int(pos[1]))
            except Exception:
                pass
        self._notify_view_visible(self.pet_view, False)
        self.pet_window.hide()

    def toggle_pet_window(self) -> None:
        if self.pet_window.get_visible():
            self.hide_pet_window()
            return
        self.show_pet_window()

    def _on_auto_island_toggled(self, item) -> None:
        self.auto_island_on_minimize = bool(item.get_active())

    def _build_tray(self):
        menu = self.Gtk.Menu()

        def add_item(label: str, callback) -> None:
            item = self.Gtk.MenuItem(label=label)
            item.connect("activate", callback)
            menu.append(item)

        def add_sep() -> None:
            menu.append(self.Gtk.SeparatorMenuItem())

        add_item("打开 Avalon 星海工作台", lambda _w: self.open_main(None))
        add_item("用 Chrome 硬件加速窗口打开", lambda _w: self.launch_chrome_app())
        add_item("快捷状态浮窗", lambda _w: self.toggle_quick_panel())
        add_item("切换桌面独立灵动岛", lambda _w: self.toggle_island_window())
        add_item("顶部停靠", lambda _w: self.set_island_dock("top", show=True))
        add_item("左侧停靠", lambda _w: self.set_island_dock("left", show=True))
        add_item("右侧停靠", lambda _w: self.set_island_dock("right", show=True))
        add_item("重置回顶部居中", lambda _w: self.reset_island_position())
        add_item("召唤 / 收起 Saber 桌面宠物", lambda _w: self.toggle_pet_window())

        auto_island_item = self.Gtk.CheckMenuItem(label="最小化时自动浮出桌面灵动岛")
        auto_island_item.set_active(self.auto_island_on_minimize)
        auto_island_item.connect("toggled", self._on_auto_island_toggled)
        menu.append(auto_island_item)
        self._auto_island_menu_item = auto_island_item

        add_sep()
        add_item("圆桌与交接", lambda _w: self.open_main("roundtable"))
        add_item("资源库", lambda _w: self.open_main("library"))
        add_item("交付成果", lambda _w: self.open_main("artifacts"))
        add_item("成员授权", lambda _w: self.open_main("grants"))
        add_item("订阅额度", lambda _w: self.open_main("allowances"))
        add_item("模型网关", lambda _w: self.open_main("gateway"))
        add_item("扩展与插件", lambda _w: self.open_main("extensions"))
        add_item("Agent 生态", lambda _w: self.open_main("agents"))
        add_sep()
        add_item("检查本机中继服务", lambda _w: self.check_health_notify())
        add_sep()
        add_item("退出 Avalon", lambda _w: self.quit_app())
        menu.show_all()

        indicator_mod, _ns = _load_indicator_module()
        if indicator_mod is not None:
            icon_arg = str(self.icon_path) if self.icon_path else "applications-internet"
            indicator = indicator_mod.Indicator.new(
                "org.avalon.relaydesk",
                icon_arg,
                indicator_mod.IndicatorCategory.APPLICATION_STATUS,
            )
            indicator.set_status(indicator_mod.IndicatorStatus.ACTIVE)
            indicator.set_title("Avalon")
            indicator.set_menu(menu)
            return indicator

        # Native X11 system tray fallback via Gtk.StatusIcon when AyatanaAppIndicator3 is absent.
        if hasattr(self.Gtk, "StatusIcon"):
            try:
                status_icon = self.Gtk.StatusIcon()
                if self.icon_path and self.icon_path.is_file():
                    status_icon.set_from_file(str(self.icon_path))
                else:
                    status_icon.set_from_icon_name("applications-internet")
                status_icon.set_tooltip_text(APP_TITLE)
                status_icon.set_visible(True)
                status_icon.connect("activate", lambda _icon: self.toggle_quick_panel())
                status_icon.connect(
                    "popup-menu",
                    lambda _icon, button, activate_time: menu.popup(
                        None, None, None, None, button, activate_time
                    ),
                )
                self._tray_menu = menu
                return status_icon
            except Exception:
                pass

        return None

    def _load_target(
        self,
        webview,
        view: str | None,
        compact: bool,
        *,
        island: bool = False,
        pet: bool = False,
    ) -> None:
        health = probe_relay(self.port)
        dock_arg = self._island_dock if island else None
        if health["ok"]:
            target = relay_view_url(self.port, view, compact=compact, island=island, pet=pet, dock=dock_arg)
            if self.auto_login and not self._session_bootstrapped:
                boot = bootstrap_loopback_session(self.port, self.state_dir)
                if boot.get("ok"):
                    cookie = self.Soup.Cookie.new(
                        "relay_session",
                        boot["cookie_value"],
                        DEFAULT_HOST,
                        "/",
                        int(boot.get("max_age", 8 * 60 * 60)),
                    )
                    cookie.set_http_only(True)
                    cookie.set_same_site_policy(self.Soup.SameSitePolicy.STRICT)
                    cm = self.web_context.get_cookie_manager()

                    def _after_cookie(_cm, _res):
                        self._session_bootstrapped = True
                        webview.load_uri(target)

                    cm.add_cookie(cookie, None, _after_cookie)
                    return
            webview.load_uri(target)
        elif SPLASH_INDEX.is_file() and not island and not pet:
            clean = resolve_view(view)
            suffix = "?panel=quick" if compact else (f"?target_view={clean}" if clean else "")
            webview.load_uri(SPLASH_INDEX.as_uri() + suffix)
            threading.Thread(target=self._start_relay_async, daemon=True).start()
        else:
            webview.load_uri(relay_view_url(self.port, view, compact=compact, island=island, pet=pet, dock=dock_arg))

    def _position_quick_panel(self) -> None:
        display = self.Gdk.Display.get_default()
        if display is None:
            return
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        if monitor is None:
            return
        geom = monitor.get_workarea()
        x = max(geom.x + 12, geom.x + geom.width - 420 - 20)
        y = geom.y + 44
        self.quick_window.move(x, y)

    def open_main(self, view: str | None) -> None:
        clean = resolve_view(view)
        current_uri = (self.main_view.get_uri() or "").strip()
        origin_prefix = f"http://{DEFAULT_HOST}:{self.port}/"
        if current_uri.startswith(origin_prefix):
            if clean is not None:
                if hasattr(self.main_view, "evaluate_javascript"):
                    script = f"window.avalonSetView && window.avalonSetView({json.dumps(clean)});"
                    self.main_view.evaluate_javascript(script, -1, None, None, None, None, None)
                else:
                    target = relay_view_url(self.port, clean, compact=False)
                    if current_uri != target:
                        self.main_view.load_uri(target)
        else:
            self._load_target(self.main_view, clean, compact=False)
        self._main_iconified = False
        self.main_window.show_all()
        self.main_window.deiconify()
        self.main_window.present()
        self._notify_view_visible(self.main_view, True)
        if should_auto_hide_island_on_restore(
            island_visible=self.island_window.get_visible(),
            island_pinned=self._island_pinned,
            quitting=self.quitting,
        ):
            self._notify_view_visible(self.island_view, False)
            self.island_window.hide()

    def launch_chrome_app(self, view: str | None = None) -> None:
        res = launch_chrome_app_window(port=self.port, view=view)
        if not res.get("ok"):
            self.send_notification("Avalon Chrome 窗口", res.get("message", "无法启动 Chrome"))

    def toggle_quick_panel(self) -> None:
        if self.quick_window.get_visible():
            self._notify_view_visible(self.quick_view, False)
            self.quick_window.hide()
            return
        self._load_target(self.quick_view, "allowances", compact=True)
        self._position_quick_panel()
        self.quick_window.show_all()
        self.quick_window.present()
        self._notify_view_visible(self.quick_view, True)

    def check_health_notify(self) -> None:
        def worker() -> None:
            health = probe_relay(self.port)
            self.GLib.idle_add(self.send_notification, "Avalon 本机中继状态", health["message"])

        threading.Thread(target=worker, daemon=True).start()

    def _on_main_delete(self, _window, _event) -> bool:
        if not self.quitting and self.indicator is not None:
            self._notify_view_visible(self.main_view, False)
            self.main_window.hide()
            if should_auto_show_island_on_minimize(
                auto_island_on_minimize=self.auto_island_on_minimize,
                island_visible=self.island_window.get_visible(),
                quitting=self.quitting,
            ):
                self.show_island(auto=True)
            return True
        self.quit_app()
        return False

    def _on_quick_delete(self, _window, _event) -> bool:
        if not self.quitting:
            self._notify_view_visible(self.quick_view, False)
            self.quick_window.hide()
            return True
        return False

    def _on_quick_focus_out(self, _window, _event) -> bool:
        if not self.quitting:
            self._notify_view_visible(self.quick_view, False)
            self.quick_window.hide()
        return False

    def _on_quick_key_press(self, _window, event) -> bool:
        if event.keyval == self.Gdk.KEY_Escape:
            self._notify_view_visible(self.quick_view, False)
            self.quick_window.hide()
            return True
        return False

    def quit_app(self) -> None:
        self.quitting = True
        self.Gtk.main_quit()

    def run(self) -> int:
        self.GLib.unix_signal_add(self.GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda: (self.quit_app(), False)[1])
        self.GLib.unix_signal_add(self.GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda: (self.quit_app(), False)[1])
        if hasattr(signal, "SIGUSR1"):
            self.GLib.unix_signal_add(
                self.GLib.PRIORITY_DEFAULT,
                signal.SIGUSR1,
                lambda: (self.open_main(None), True)[1],
            )
        self.Gtk.main()
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Avalon native Linux desktop launcher (GTK 3 + WebKit2 4.1)")
    parser.add_argument("--port", type=int, default=initial_port(), help="Local Avalon RelayDesk loopback port (default: 8765)")
    parser.add_argument("--view", default=None, help="Initial view (roundtable, library, artifacts, gateway, extensions, etc.)")
    parser.add_argument("--minimized", action="store_true", help="Start minimized to system tray")
    parser.add_argument("--island-only", action="store_true", help="Launch directly into the always-on-top desktop floating Dynamic Island")
    parser.add_argument("--pet-only", action="store_true", help="Launch directly into the always-on-top transparent Saber desktop pet")
    parser.add_argument(
        "--no-minimize-island",
        action="store_true",
        help="Do not automatically show the floating desktop Dynamic Island when minimizing or closing to tray",
    )
    parser.add_argument("--system-frame", action="store_true", help="Use standard OS window titlebar instead of frameless dark chrome")
    parser.add_argument("--no-auto-login", action="store_true", help="Do not auto-authenticate using local owner token")
    parser.add_argument("--replace", action="store_true", help="Terminate any existing Avalon desktop shell for this port and take over")
    parser.add_argument("--chrome-app", action="store_true", help="Open Avalon in a hardware-accelerated Chrome --app window and exit")
    parser.add_argument("--check-health", action="store_true", help="Probe local relay health as JSON and exit")
    parser.add_argument("--install-desktop", action="store_true", help="Install ~/.local/share/applications/avalon.desktop")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not 1 <= args.port <= 65535:
        print("端口号必须在 1 到 65535 之间", file=sys.stderr)
        return 2

    if args.chrome_app:
        res = launch_chrome_app_window(port=args.port, view=args.view)
        if not res.get("ok"):
            print(res.get("message", "无法启动 Chrome 窗口"), file=sys.stderr)
            return 1
        print(res.get("message", ""))
        return 0

    if args.check_health:
        payload = {
            "desktop": desktop_info(
                args.port,
                frameless=not args.system_frame,
                auto_island_on_minimize=not args.no_minimize_island,
            ),
            "relay": probe_relay(args.port),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload["relay"]["ok"] else 1

    if args.install_desktop:
        installed = install_desktop_entry()
        print(f"Installed desktop entry: {installed}")
        return 0

    state_dir = REPO_ROOT / ".relay"
    lock_fh, existing_pid = acquire_single_instance_lock(
        state_dir,
        args.port,
        replace=bool(args.replace),
    )
    if fcntl is not None and lock_fh is None:
        if existing_pid and hasattr(signal, "SIGUSR1"):
            try:
                os.kill(existing_pid, signal.SIGUSR1)
            except OSError:
                pass
        print(f"Avalon 桌面端已在运行（PID {existing_pid or 'unknown'}），已唤醒现有窗口。", file=sys.stderr)
        return 0

    try:
        app = AvalonNativeApp(
            port=args.port,
            initial_view=args.view,
            start_minimized=args.minimized,
            frameless=not args.system_frame,
            auto_login=not args.no_auto_login,
            island_only=args.island_only,
            pet_only=args.pet_only,
            auto_island_on_minimize=not args.no_minimize_island,
        )
        return app.run()
    finally:
        if lock_fh is not None:
            try:
                lock_fh.close()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
