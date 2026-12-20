"""Per-account, machine-local process ownership. SQLite also releases locks on SIGKILL."""
from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3


class OwnerBusy(RuntimeError):
    pass


@contextmanager
def owner_file(path, *, wait_seconds=0):
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    os.close(fd)
    guard = sqlite3.connect(path, timeout=wait_seconds)
    try:
        try:
            guard.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise OwnerBusy("同一身份或常驻实例已在运行，请核对原有进程。") from None
            raise
        yield
    finally:
        guard.close()


@contextmanager
def worker_owner(agent, endpoint, token):
    # The token key also fences equivalent URLs; the identity key covers token rotation.
    if os.name == "nt":
        state = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    else:
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    directory = state / "relaydesk" / "worker-owners"
    # On Windows, Python 3.13 maps mode=0o700 to a protected Administrators/SYSTEM/OWNER-RIGHTS
    # DACL that blocks non-elevated logon tasks if an elevated run created the directory first.
    directory.mkdir(mode=0o777 if os.name == "nt" else 0o700, parents=True, exist_ok=True)
    keys = ("identity\0" + agent + "\0" + endpoint, "credential\0" + token)
    with ExitStack() as held:
        for key in keys:
            name = hashlib.sha256(key.encode()).hexdigest() + ".sqlite"
            # A terminated Windows worker can briefly retain OS locks even after
            # the parent observes process exit. Still require exclusive ownership.
            held.enter_context(owner_file(directory / name, wait_seconds=0.25 if os.name == "nt" else 0))
        yield
