"""A local wake-up hint for a committed handoff; SQLite remains authoritative."""
from contextlib import contextmanager, ExitStack
import errno
import hashlib
import os
from pathlib import Path
import select
import socket
import sqlite3
import struct
import sys
import time


def address(state, actor, sender, post):
    fields = (str(Path(state).resolve()), actor, sender, post)
    key = hashlib.sha256("\0".join(fields).encode()).hexdigest()
    # Linux abstract sockets work on projects mounted on filesystems without sockets.
    return f"\0relaydesk-handoff-{os.getuid()}-{key}"


def notify(state, actor, sender, post):
    if sys.platform != "linux":
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.setblocking(False)
            channel.sendto(b"+", address(state, actor, sender, post))
    except OSError:
        # A stopped listener or a full socket queue is fine. A durable message
        # is recovered by the initial scan or the inexpensive cursor check.
        pass


@contextmanager
def subscribed(state, actor, sender, post):
    if sys.platform != "linux":
        yield time.sleep
        return
    credentials = struct.Struct("3i")
    with ExitStack() as stack:
        try:
            channel = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
            channel.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            channel.bind(address(state, actor, sender, post))
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EACCES, errno.EAFNOSUPPORT,
                                 errno.EPROTONOSUPPORT, errno.ENOPROTOOPT):
                raise
            stack.close()
            route = state, actor, sender, post
            last = cursor(*route)

            def wait_for_commit(timeout):
                nonlocal last
                deadline = time.monotonic() + timeout
                while True:
                    latest = cursor(*route)
                    if latest != last:
                        last = latest
                        return True
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    time.sleep(min(1, remaining))

            yield wait_for_commit
            return

        def wait(timeout):
            deadline = time.monotonic() + timeout
            while select.select([channel], [], [], max(0, deadline - time.monotonic()))[0]:
                data, controls, _, _ = channel.recvmsg(1, socket.CMSG_SPACE(credentials.size))
                if data == b"+" and any(
                        level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS
                        and len(raw) == credentials.size and credentials.unpack(raw)[1] == os.getuid()
                        for level, kind, raw in controls):
                    return True
                if time.monotonic() >= deadline:
                    break
            return False

        yield wait


def cursor(state, actor, sender, post):
    """The largest committed handoff row for this route, including closed admissions."""
    uri = (Path(state) / "central.sqlite").resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='peer_handoff_messages'").fetchone():
            return 0
        return db.execute("""SELECT COALESCE(MAX(h.rowid),0) FROM peer_handoff_messages h
            JOIN peer_handoff_routes r ON r.id=h.route WHERE r.thread=? AND r.peer=? AND r.lead=?""",
                          (post, actor, sender)).fetchone()[0]
    finally:
        db.close()
