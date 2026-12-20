"""Filesystem-aware SQLite configuration to avoid WAL shm failures on NTFS/FUSE/network mounts."""
from pathlib import Path
import re
import sqlite3
import sys
import time


NO_WAL_SHM_FSTYPES = frozenset({
    "ntfs",
    "ntfs3",
    "fuseblk",
    "fuse",
    "cifs",
    "smb",
    "smb3",
    "nfs",
    "nfs4",
    "sshfs",
    "vfat",
    "exfat",
    "msdos",
})

_VALID_SYNCHRONOUS = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})
_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")
_DEFAULT_MOUNTS = "/proc/mounts"


def _is_memory_path(db_path: str | Path) -> bool:
    raw = str(db_path)
    return raw == ":memory:" or raw.startswith("file::memory:")


def _unescape_mount_path(raw: str) -> str:
    return _OCTAL_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), raw)


def _resolve_target(path: str | Path) -> Path:
    target = Path(path).expanduser()
    try:
        return target.resolve(strict=False)
    except OSError:
        tail = []
        current = target
        while not current.exists() and current != current.parent:
            tail.append(current.name)
            current = current.parent
        try:
            base = current.resolve(strict=False)
        except OSError:
            base = current if current.is_absolute() else Path.cwd() / current
        for part in reversed(tail):
            base = base / part
        return base


def filesystem_type(path: str | Path, *, mounts_path: str | Path = _DEFAULT_MOUNTS) -> str | None:
    """Return the lowercase Linux filesystem type for path by matching the longest mountpoint."""
    if _is_memory_path(path):
        return None
    if str(mounts_path) == _DEFAULT_MOUNTS and not sys.platform.startswith("linux"):
        return None
    try:
        mounts_text = Path(mounts_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    target_str = str(_resolve_target(path))
    best_len = -1
    best_fs = None
    for line in mounts_text.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mountpoint = _unescape_mount_path(parts[1])
        mp_clean = mountpoint.rstrip("/") or "/"
        fstype = parts[2].strip().lower()
        if not fstype:
            continue
        if mp_clean == "/":
            matched = target_str.startswith("/")
        else:
            matched = target_str == mp_clean or target_str.startswith(mp_clean + "/")
        if matched and len(mp_clean) >= best_len:
            best_len = len(mp_clean)
            best_fs = fstype
    return best_fs


def supports_wal_shm(path: str | Path, *, mounts_path: str | Path = _DEFAULT_MOUNTS) -> bool:
    """Return False for filesystems where SQLite WAL shared-memory mmap is unreliable or unsupported."""
    if _is_memory_path(path):
        return False
    fstype = filesystem_type(path, mounts_path=mounts_path)
    if fstype is None:
        return True
    if fstype in NO_WAL_SHM_FSTYPES or fstype.startswith("fuse."):
        return False
    return True


def _is_ioerr_or_shm(exc: BaseException) -> bool:
    message = str(exc).lower()
    if "disk i/o" in message or "shm" in message or "ioerr" in message:
        return True
    code = getattr(exc, "sqlite_errorcode", None)
    sqlite_ioerr = getattr(sqlite3, "SQLITE_IOERR", 10)
    if isinstance(code, int) and (code == sqlite_ioerr or (code & 0xFF) == sqlite_ioerr):
        return True
    return False


def configure_connection(
    conn: sqlite3.Connection,
    db_path: str | Path,
    *,
    timeout_ms: int = 10000,
    set_journal: bool = False,
    synchronous: str | None = None,
) -> str | None:
    """Apply busy_timeout and (optionally) filesystem-safe journal_mode & synchronous pragmas."""
    sync_mode = None
    if synchronous is not None:
        sync_mode = str(synchronous).strip().upper()
        if sync_mode not in _VALID_SYNCHRONOUS:
            raise ValueError(f"Unsupported SQLite synchronous mode: {synchronous}")

    conn.execute(f"PRAGMA busy_timeout={max(0, int(timeout_ms))}")

    if _is_memory_path(db_path):
        return None

    active_mode = None
    if set_journal:
        mode = "WAL" if supports_wal_shm(db_path) else "DELETE"
        for attempt in range(5):
            try:
                row = conn.execute(f"PRAGMA journal_mode={mode}").fetchone()
                active_mode = (row[0] if row else mode).lower()
                break
            except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
                if mode == "WAL" and _is_ioerr_or_shm(exc):
                    mode = "DELETE"
                    try:
                        row = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
                        active_mode = (row[0] if row else "delete").lower()
                        break
                    except (sqlite3.OperationalError, sqlite3.DatabaseError):
                        if attempt == 4:
                            raise
                        time.sleep(0.15 * (attempt + 1))
                        continue
                if attempt == 4:
                    raise
                time.sleep(0.15 * (attempt + 1))

    if sync_mode is not None:
        conn.execute(f"PRAGMA synchronous={sync_mode}")

    return active_mode
