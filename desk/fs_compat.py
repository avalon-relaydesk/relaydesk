"""Cross-platform filesystem, venv resolution, and process-tree helpers for Avalon / RelayDesk.

Centralizes Windows/POSIX differences:
- Avoids Python 3.13's Windows `mkdir(0o700)` DACL lockout (which grants Administrators/SYSTEM/
  OWNER-RIGHTS and blocks non-elevated Task Scheduler runs).
- Idempotently applies current-user protected NTFS ACLs via `desk.windows_acl` when requested.
- Resolves `.venv` / `.mcp-venv` / `.saber-venv` Python interpreters across `bin/python` (POSIX)
  and `Scripts/python.exe` (Windows) without dereferencing venv symlinks.
- Terminates child process trees cleanly on both POSIX (`os.killpg`) and Windows (`taskkill /T /F`).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import uuid

_WIN_RETRY_ERRNOS = frozenset({5, 13, 32, 33})  # ACCESS_DENIED / EACCES / SHARING_VIOLATION / LOCK_VIOLATION


def _is_windows_retryable_oserror(exc: OSError) -> bool:
    if os.name != "nt":
        return False
    winerr = getattr(exc, "winerror", None)
    if winerr in _WIN_RETRY_ERRNOS:
        return True
    if isinstance(exc, PermissionError):
        return True
    return False


def atomic_replace(
    src: str | Path,
    dst: str | Path,
    *,
    retries: int = 8,
    base_delay: float = 0.015,
) -> None:
    """Atomically replace `dst` with `src`, retrying transient Windows sharing locks."""
    src_str = os.fspath(src)
    dst_str = os.fspath(dst)
    attempts = max(1, int(retries)) if os.name == "nt" else 1
    for attempt in range(attempts):
        try:
            os.replace(src_str, dst_str)
            return
        except OSError as exc:
            if attempt + 1 >= attempts or not _is_windows_retryable_oserror(exc):
                raise
            time.sleep(min(0.25, base_delay * (1.5 ** attempt)))


def atomic_write_bytes(
    path: str | Path,
    data: bytes,
    *,
    mode: int = 0o600,
    create_parents: bool = True,
) -> Path:
    """Write bytes atomically with fsync, Windows replace retry, and guaranteed temp cleanup."""
    target = Path(path)
    if create_parents:
        ensure_private_dir(target.parent, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        ensure_private_file_permissions(tmp_path, mode)
        atomic_replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def atomic_write_text(
    path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int = 0o600,
    create_parents: bool = True,
) -> Path:
    """Write UTF-8 text atomically with fsync, Windows replace retry, and guaranteed temp cleanup."""
    return atomic_write_bytes(
        path,
        text.encode(encoding),
        mode=mode,
        create_parents=create_parents,
    )


class ProcessJobObject:
    """Windows Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`); safe no-op on POSIX."""

    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    def __init__(self) -> None:
        self._handle = None
        self._kernel32 = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            # Use a private WinDLL handle so we never mutate global ctypes.windll.kernel32 signatures.
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                wintypes.LPVOID,
                wintypes.DWORD,
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                handle,
                self._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(handle)
                return
            self._kernel32 = kernel32
            self._handle = handle
        except Exception:
            self._kernel32 = None
            self._handle = None

    @property
    def active(self) -> bool:
        return self._handle is not None

    def assign(self, proc: subprocess.Popen) -> bool:
        if self._handle is None or self._kernel32 is None or os.name != "nt" or proc is None:
            return False
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle:
            return False
        try:
            return bool(self._kernel32.AssignProcessToJobObject(self._handle, int(proc_handle)))
        except Exception:
            return False

    def close(self) -> None:
        handle = self._handle
        kernel32 = self._kernel32
        self._handle = None
        self._kernel32 = None
        if handle is not None and kernel32 is not None and os.name == "nt":
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def windows_creationflags() -> int:
    """Return `CREATE_NO_WINDOW` on Windows, or 0 on POSIX."""
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def ensure_private_dir(
    path: str | Path,
    *,
    parents: bool = True,
    exist_ok: bool = True,
    protect_acl: bool = False,
) -> Path:
    """Create a private directory safely on both POSIX and Windows.

    On POSIX, enforces mode `0o700`.
    On Windows (`os.name == "nt"`), avoids Python 3.13's broken `mkdir(0o700)` DACL
    mapping by using `0o777` (inheriting parent user ACLs) and, when `protect_acl=True`,
    idempotently enforces a current-user-only protected NTFS DACL via `desk.windows_acl`.
    """
    target = Path(path)
    if os.name != "nt":
        target.mkdir(mode=0o700, parents=parents, exist_ok=exist_ok)
        return target

    if protect_acl:
        if parents and target.parent != target:
            target.parent.mkdir(mode=0o777, parents=True, exist_ok=True)
        if not exist_ok and target.exists():
            raise FileExistsError(f"Directory already exists: {target}")
        from . import windows_acl

        windows_acl.private_directory(target)
        return target

    target.mkdir(mode=0o777, parents=parents, exist_ok=exist_ok)
    return target


@contextmanager
def private_tempdir(parent: str | Path, *, prefix: str = ".tmp-"):
    """Create a private staging directory inside `parent` without Windows `mkdir(0o700)` lockout."""
    base = Path(parent)
    ensure_private_dir(base, parents=True, exist_ok=True)
    stage = base / f"{prefix}{uuid.uuid4().hex}"
    ensure_private_dir(stage, parents=False, exist_ok=False)
    try:
        yield stage
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def resolve_venv_python(
    root: str | Path,
    venv_name: str = ".venv",
    *,
    prefer_pythonw: bool = False,
) -> Path | None:
    """Locate a virtual environment's Python interpreter on POSIX or Windows.

    Keeps the venv path intact (via `os.path.abspath`, never `Path.resolve()`) so
    venv symlinks retain access to their `pyvenv.cfg` and `site-packages`.
    """
    venv_dir = Path(os.path.abspath(str(Path(root) / venv_name)))
    if os.name == "nt":
        candidates = (
            (["Scripts/pythonw.exe"] if prefer_pythonw else [])
            + ["Scripts/python.exe", "Scripts/python3.exe", "bin/python", "bin/python3"]
        )
    else:
        candidates = ["bin/python", "bin/python3", "Scripts/python.exe"]

    for rel in candidates:
        candidate = venv_dir / rel
        if candidate.is_file():
            return candidate
    return None


def terminate_pid_tree(pid: int, *, sig: int = signal.SIGTERM, force: bool = True) -> bool:
    """Terminate a process tree by PID across POSIX and Windows (`taskkill /T /F`)."""
    if not pid or int(pid) <= 0:
        return False
    pid_int = int(pid)
    if os.name == "posix":
        target_sig = getattr(signal, "SIGKILL", sig) if force else sig
        killpg_fn = getattr(os, "killpg", None)
        if killpg_fn is not None:
            try:
                killpg_fn(pid_int, target_sig)
                return True
            except (ProcessLookupError, PermissionError, OSError):
                # Do NOT return early on ESRCH: a child launched without start_new_session=True
                # is not a process group leader (pid != pgid), so fall through to os.kill(pid).
                pass
        try:
            os.kill(pid_int, target_sig)
            return True
        except ProcessLookupError:
            return True
        except OSError:
            return False

    taskkill = shutil.which("taskkill") or str(
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
    )
    args = [taskkill, "/PID", str(pid_int), "/T"]
    if force:
        args.append("/F")
    try:
        res = subprocess.run(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            creationflags=windows_creationflags(),
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def terminate_process_tree(
    proc: subprocess.Popen,
    *,
    sig: int = signal.SIGTERM,
    force: bool = False,
) -> None:
    """Terminate a child process and its descendants across POSIX and Windows."""
    if proc is None:
        return
    if os.name == "posix":
        target_sig = getattr(signal, "SIGKILL", sig) if force else sig
        killpg_fn = getattr(os, "killpg", None)
        if killpg_fn is not None:
            try:
                killpg_fn(proc.pid, target_sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                # Fall through to direct child termination if pid is not a process group leader.
                pass
        try:
            if proc.poll() is None:
                if force:
                    proc.kill()
                elif target_sig == signal.SIGTERM:
                    proc.terminate()
                else:
                    proc.send_signal(target_sig)
        except (ProcessLookupError, OSError):
            pass
        return

    # Windows (`os.name == "nt"`): kill entire tree via taskkill /PID <pid> /T /F.
    # For CREATE_NO_WINDOW console-less children, taskkill without /F fails with WM_CLOSE refusal,
    # so always run with /F when force=True and fall back to /T /F if graceful kill fails.
    alive = proc.poll() is None
    if not alive and not force:
        return
    if terminate_pid_tree(proc.pid, sig=sig, force=force):
        return
    if alive and not force:
        # Escalate to /T /F when graceful taskkill failed on headless console-less processes.
        if terminate_pid_tree(proc.pid, sig=sig, force=True):
            return
    try:
        if proc.poll() is None:
            if force:
                proc.kill()
            else:
                proc.terminate()
    except OSError:
        pass


def ensure_private_file_permissions(path: str | Path, mode: int = 0o600) -> None:
    """Apply restrictive POSIX file permissions; no-op on Windows where NTFS DACLs apply."""
    if os.name == "nt":
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def default_python_executable(*, prefer_pythonw: bool = False) -> Path:
    """Return the current Python executable (optionally preferring pythonw.exe on Windows)."""
    exe = Path(os.path.abspath(sys.executable))
    if os.name == "nt" and prefer_pythonw:
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return pythonw
    return exe


def ensure_headless_stdio(log_path: str | Path | None = None):
    """Ensure `sys.stdout` and `sys.stderr` are valid streams when running under Windows `pythonw.exe`.

    Under `pythonw.exe` (GUI subsystem without console), `sys.stdout` and `sys.stderr` are `None`,
    which crashes stdlib/third-party loggers (`uvicorn`, `http.server`, `traceback`) calling
    `.write()` or `.isatty()`. Returns the opened file handle if one was created, else None.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return None
    handle = None
    if log_path is not None:
        try:
            target = Path(log_path)
            ensure_private_dir(target.parent, parents=True, exist_ok=True)
            handle = open(target, "a", encoding="utf-8", errors="replace", buffering=1)
        except OSError:
            handle = None
    if handle is None:
        handle = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stdout is None:
        sys.stdout = handle
    if sys.stderr is None:
        sys.stderr = handle
    return handle


def _safe_home_dir(home: Path | None = None, env: Mapping[str, str] | None = None) -> Path | None:
    if home is not None:
        return Path(home)
    if env is not None:
        for key in ("HOME", "USERPROFILE"):
            val = str(env.get(key) or "").strip()
            if val:
                return Path(val)
    try:
        return Path.home()
    except RuntimeError:
        return None


def macos_extra_search_dirs(home: Path | None = None) -> list[Path]:
    """Return standard macOS Homebrew, user-bin, and IDE CLI dirs omitted from launchd/.app PATH."""
    base_home = _safe_home_dir(home=home)
    candidates: list[Path] = [
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
        Path("/usr/local/sbin"),
    ]
    if base_home is not None:
        candidates.extend([
            base_home / ".local" / "bin",
            base_home / ".cargo" / "bin",
            base_home / ".npm-global" / "bin",
            base_home / ".bun" / "bin",
            base_home / ".volta" / "bin",
            base_home / ".asdf" / "shims",
            base_home / ".mise" / "shims",
        ])
    candidates.extend([
        Path("/Applications/Cursor.app/Contents/Resources/app/bin"),
        Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin"),
        Path("/Applications/Windsurf.app/Contents/Resources/app/bin"),
        Path("/Applications/Antigravity.app/Contents/Resources/app/bin"),
    ])
    if base_home is not None:
        candidates.extend([
            base_home / "Applications" / "Cursor.app" / "Contents" / "Resources" / "app" / "bin",
            base_home / "Applications" / "Visual Studio Code.app" / "Contents" / "Resources" / "app" / "bin",
            base_home / "Applications" / "Windsurf.app" / "Contents" / "Resources" / "app" / "bin",
            base_home / "Applications" / "Antigravity.app" / "Contents" / "Resources" / "app" / "bin",
        ])
        nvm_versions = base_home / ".nvm" / "versions" / "node"
        try:
            if nvm_versions.is_dir():
                node_bins = sorted(
                    (entry / "bin" for entry in nvm_versions.iterdir() if entry.is_dir() and (entry / "bin").is_dir()),
                    key=lambda p: p.parent.name,
                    reverse=True,
                )
                candidates.extend(node_bins[:4])
        except OSError:
            pass
    out: list[Path] = []
    seen: set[str] = set()
    for item in candidates:
        key = item.as_posix()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _format_path_entry(item: str | Path) -> str:
    if isinstance(item, Path):
        if os.name == "nt" and not item.drive and item.as_posix().startswith("/"):
            return item.as_posix()
        return str(item)
    return str(item or "").strip()


def _platform_extra_search_dirs(env: Mapping[str, str], *, home: Path | None = None) -> list[Path]:
    eff_home = _safe_home_dir(home=home, env=env)
    if sys.platform == "darwin":
        return macos_extra_search_dirs(home=eff_home)
    if sys.platform == "win32" or os.name == "nt":
        dirs: list[Path] = []
        if env.get("APPDATA"):
            dirs.append(Path(env["APPDATA"]) / "npm")
        if env.get("LOCALAPPDATA"):
            dirs.extend([
                Path(env["LOCALAPPDATA"]) / "Microsoft" / "WindowsApps",
                Path(env["LOCALAPPDATA"]) / "Programs",
            ])
        if eff_home is not None:
            dirs.extend([
                eff_home / ".local" / "bin",
                eff_home / ".cargo" / "bin",
                eff_home / ".bun" / "bin",
            ])
        return dirs
    dirs = []
    if eff_home is not None:
        dirs.extend([
            eff_home / ".local" / "bin",
            eff_home / ".cargo" / "bin",
            eff_home / ".npm-global" / "bin",
            eff_home / ".bun" / "bin",
        ])
    dirs.append(Path("/usr/local/bin"))
    return dirs


def augmented_path_env(
    env: Mapping[str, str] | None = None,
    *,
    extra_dirs: Iterable[str | Path] | None = None,
    home: Path | None = None,
) -> dict[str, str]:
    """Return a copy of `env` whose PATH includes platform-standard CLI directories (deduplicated)."""
    out = dict(os.environ if env is None else env)
    path_key = "PATH"
    existing_raw = ""
    for key in out:
        if key.upper() == "PATH":
            path_key = key
            existing_raw = str(out.get(key) or "")
            break

    raw_additions: list[str] = []
    if extra_dirs:
        for item in extra_dirs:
            text = _format_path_entry(item)
            if text:
                raw_additions.append(text)
    for item in _platform_extra_search_dirs(out, home=home):
        text = _format_path_entry(item)
        if text:
            raw_additions.append(text)

    has_win_drive = any(
        len(s) >= 2 and s[1] == ":" and s[0].isalpha()
        for s in (existing_raw, *raw_additions)
    )
    use_posix_sep = (sys.platform == "darwin") and (not has_win_drive) and (";" not in existing_raw)
    sep = ":" if use_posix_sep else os.pathsep

    existing_parts = [p for p in existing_raw.split(sep) if p] if existing_raw else []
    merged: list[str] = []
    seen: set[str] = set()
    for part in (*existing_parts, *raw_additions):
        norm = part.lower() if (os.name == "nt" and sys.platform != "darwin") else part
        if norm not in seen:
            seen.add(norm)
            merged.append(part)
    out[path_key] = sep.join(merged)
    return out


def which_cross_platform(
    name: str,
    *,
    extra_dirs: Iterable[str | Path] | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve an executable across Windows, Linux, and macOS (including Homebrew / launchd PATH)."""
    clean_name = str(name or "").strip()
    if not clean_name:
        return None
    eff_env = augmented_path_env(env, extra_dirs=extra_dirs)
    eff_path = None
    for key, val in eff_env.items():
        if key.upper() == "PATH":
            eff_path = val
            break
    try:
        found = shutil.which(clean_name, path=eff_path)
    except TypeError:
        # Preserve compatibility with 1-arg test mocks like `patch("...shutil.which", side_effect=dict.get)`.
        found = shutil.which(clean_name)
    if found:
        return found

    # Direct file scan over explicit `extra_dirs` and platform search dirs (handles POSIX/macOS
    # executables without PATHEXT suffixes when tested under Windows mocks, and Homebrew dirs).
    # If `shutil.which` was monkeypatched in a test and no `extra_dirs` were explicitly provided,
    # respect the mock instead of leaking binaries installed on the host machine.
    which_is_mocked = getattr(shutil.which, "__module__", "") != "shutil"
    scan_dirs: list[Path] = []
    if extra_dirs:
        scan_dirs.extend(Path(d) for d in extra_dirs if str(d or "").strip())
    if not which_is_mocked:
        scan_dirs.extend(_platform_extra_search_dirs(eff_env))
    suffixes = ("", ".exe", ".cmd", ".bat") if (os.name == "nt" and sys.platform != "darwin") else ("",)
    for directory in scan_dirs:
        for suffix in suffixes:
            candidate = directory / f"{clean_name}{suffix}"
            try:
                if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                    return str(candidate)
            except OSError:
                continue
    return None


def open_url_in_browser(url: str) -> list[str]:
    """Build the platform-native argv to open an HTTP(S) URL in the default browser."""
    clean_url = str(url or "").strip()
    if not clean_url or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean_url):
        raise ValueError("无效的浏览器打开地址")
    parsed = urlsplit(clean_url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("仅允许在浏览器中打开 http:// 或 https:// 地址")
    if sys.platform == "darwin":
        return ["open", clean_url]
    if sys.platform == "win32":
        return ["rundll32.exe", "url.dll,FileProtocolHandler", clean_url]
    if shutil.which("xdg-open"):
        return ["xdg-open", clean_url]
    if shutil.which("gio"):
        return ["gio", "open", clean_url]
    return ["xdg-open", clean_url]
