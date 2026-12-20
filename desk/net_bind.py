"""Windows-safe exclusive TCP binding and canonical per-service port lock paths.

On Windows, enabling ``SO_REUSEADDR`` on a listening TCP socket allows a second
process to silently bind the exact same ``(host, port)`` tuple ("ghost dual-bind"),
causing intermittent traffic routing to stale or duplicate local daemons.

This module exports the shared primitives reused across Avalon services:
- ``apply_exclusive_bind(sock)``: sets ``SO_EXCLUSIVEADDRUSE`` on Windows when available.
- ``ExclusiveTCPServerMixin``: overrides ``server_bind()`` to enforce exclusive
  binding on Windows (``allow_reuse_address = False`` + ``SO_EXCLUSIVEADDRUSE``)
  while preserving ``allow_reuse_address = True`` on POSIX.
- ``service_port_lock_path(state_dir, service_name, port)``: builds the canonical
  ``<state_dir>/<service_name>-<port>.lock.sqlite`` lock file path.
- ``service_port_lock(state_dir, service_name, port)``: context manager using
  ``desk.runtime.owner_file`` for standalone CLI processes (zero zombie locks).
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import socket

from .fs_compat import ensure_private_dir
from .runtime import owner_file

_SAFE_SERVICE_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def apply_exclusive_bind(sock) -> None:
    """Apply ``SO_EXCLUSIVEADDRUSE`` on Windows sockets to prevent silent dual-binding."""
    if sock is None or os.name != "nt":
        return
    exclusive_opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
    if exclusive_opt is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, exclusive_opt, 1)
    except OSError:
        # Keep non-fatal fallback; disabling SO_REUSEADDR still avoids reuse hijacking.
        pass


class ExclusiveTCPServerMixin:
    """TCPServer / ThreadingHTTPServer mixin enforcing exclusive bind on Windows."""

    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt":
            self.allow_reuse_address = False
            if hasattr(self, "allow_reuse_port"):
                self.allow_reuse_port = False
            apply_exclusive_bind(getattr(self, "socket", None))
        else:
            self.allow_reuse_address = True
        super().server_bind()


def service_port_lock_path(state_dir: str | Path, service_name: str, port: int) -> Path:
    """Build canonical `<state_dir>/<service_name>-<port>.lock.sqlite` path."""
    base = Path(state_dir)
    raw_name = str(service_name or "").strip()
    clean_name = _SAFE_SERVICE_NAME_RE.sub("-", raw_name).strip("-_")
    if not clean_name:
        raise ValueError("service_name 不能为空")
    if isinstance(port, bool):
        raise ValueError("port 须为整数端口")
    port_num = int(port)
    if not 0 <= port_num <= 65535:
        raise ValueError("port 须介于 0 和 65535 之间")
    return base / f"{clean_name}-{port_num}.lock.sqlite"


def default_lock_state_dir() -> Path:
    """Fallback per-user state directory for standalone CLI port locks when `--state` is omitted."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "relaydesk" / "service-locks"


def is_supervised_process() -> bool:
    """Return True when the current process is managed by `desk.service`."""
    return str(os.environ.get("AVALON_SUPERVISED") or "").strip() == "1"


@contextmanager
def service_port_lock(state_dir: str | Path | None, service_name: str, port: int):
    """Acquire an exclusive SQLite port lock for standalone runs; no-op for ephemeral port 0."""
    if isinstance(port, bool):
        raise ValueError("port 须为整数端口")
    port_num = int(port)
    if port_num == 0:
        yield None
        return
    target_dir = Path(state_dir) if state_dir is not None else default_lock_state_dir()
    ensure_private_dir(target_dir, parents=True, exist_ok=True)
    lock_path = service_port_lock_path(target_dir, service_name, port_num)
    with owner_file(lock_path):
        yield lock_path


__all__ = [
    "ExclusiveTCPServerMixin",
    "apply_exclusive_bind",
    "default_lock_state_dir",
    "is_supervised_process",
    "service_port_lock",
    "service_port_lock_path",
]
