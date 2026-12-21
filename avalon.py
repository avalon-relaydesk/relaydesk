"""Linux file-mailbox client. Run with python3 -I -B avalon.py --help."""
import argparse
from contextlib import contextmanager
import ctypes
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import select
import stat
import struct
import sys
import tempfile
import time
import uuid

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from desk import __version__
from desk.cloud_actor import Mailbox
from desk.cloud_worker import load_message, prepare_mailbox, publish_once, validate_reply


def emit(**data):
    print(json.dumps(data, ensure_ascii=True, separators=(",", ":")), flush=True)


def reference(item):
    raw = json.dumps(item, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def events(folder):
    """Arm before scanning. Reject stale watches instead of following a moved mailbox."""
    libc = ctypes.CDLL(None, use_errno=True)
    new = libc.inotify_init1
    new.argtypes = [ctypes.c_int]
    add = libc.inotify_add_watch
    add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    fd = new(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "inotify unavailable")
    try:
        old = folder.lstat()
        if not stat.S_ISDIR(old.st_mode) or old.st_uid != os.getuid() or old.st_mode & 0o077:
            raise ValueError("private request folder required")
        # CLOSE_WRITE, MOVED_TO, CREATE (hard-link publication), DELETE_SELF,
        # MOVE_SELF, ONLYDIR and DONT_FOLLOW. Ignore the writer's staging names.
        if add(fd, os.fsencode(folder), 0x008 | 0x080 | 0x100 | 0x400 | 0x800 | 0x03000000) < 0:
            raise OSError(ctypes.get_errno(), "cannot watch mailbox")
        if not os.path.samestat(old, folder.lstat()):
            raise ValueError("mailbox replaced")
        yield fd, old
    finally:
        os.close(fd)


def arrival(box, watch, timeout):
    fd, old = watch
    end = time.monotonic() + timeout
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            return []
        data = os.read(fd, 65536)
        offset = 0
        rescan = False
        while offset < len(data):
            _, mask, _, size = struct.unpack_from("iIII", data, offset)
            offset += 16
            name = data[offset:offset + size].rstrip(b"\0")
            offset += size
            if mask & (0x400 | 0x800 | 0x2000 | 0x8000):
                raise ValueError("mailbox removed")
            rescan |= bool(mask & 0x4000) or name.endswith(b".json")
        if not os.path.samestat(old, box.requests.lstat()):
            raise ValueError("mailbox changed")
        if rescan:
            items = box.pending()
            if items:
                return items


def self_test(stdio):
    # A disposable member. No live routes, agents, network calls or chat receipts.
    with tempfile.TemporaryDirectory(prefix="relaydesk-test-") as tmp:
        root = prepare_mailbox(Path(tmp) / "box", "sample")
        box = Mailbox(root, "sample")
        with events(box.requests) as watch:
            if box.pending():
                raise ValueError("unexpected messages")
            nonce = secrets.token_hex(8)
            if stdio:
                emit(status="ready", mode="synthetic", version=__version__)
                nonce = sys.stdin.buffer.readline(20).decode("ascii").rstrip("\r\n")
                if not re.fullmatch("[a-f0-9]{16}", nonce):
                    raise ValueError("invalid test input")
            request = dict(v=1, actor="sample", task=str(uuid.uuid4()), thread=str(uuid.uuid4()),
                           stage="ask", prompt="Check " + nonce, challenge=secrets.token_urlsafe(32),
                           expires_at=(datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat())
            start = time.monotonic_ns()
            publish_once(box.requests / (request["task"] + ".json"), request)
            if arrival(box, watch, 5) != [request]:
                raise ValueError("missing event")
            wake_us = (time.monotonic_ns() - start) // 1000
            reply = "Test " + nonce
            if box.reply(request["task"], request["challenge"], reply) != "submitted":
                raise ValueError("missing reply")
            answer = load_message(box.replies / (request["task"] + ".json"))
            if validate_reply(answer, request) != reply or box.pending():
                raise ValueError("unverified reply")
        emit(status="ok", mode="synthetic", version=__version__, arch=platform.machine(),
             event="inotify", event_us=wake_us, echo=nonce, reply="verified")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--version", action="version", version=__version__)
    sub = cli.add_subparsers(dest="action", required=True)
    sub.add_parser("self-test", help="isolated synthetic request and reply").add_argument(
        "--stdio", action="store_true", help="read one test nonce after ready")
    for op in ("wait", "read", "reply"):
        arg = sub.add_parser(op)
        arg.add_argument("--mailbox", type=Path, required=True)
        arg.add_argument("--actor", required=True)
        if op == "wait":
            arg.add_argument("--timeout", type=int, default=300, help="one wait, 1 to 86400 seconds")
        else:
            arg.add_argument("--task", required=True)
        if op == "reply":
            arg.add_argument("--ref", required=True, help="reference returned by read")
    args = cli.parse_args()
    if sys.platform != "linux" or sys.version_info < (3, 11):
        cli.error("Linux with Python 3.11+ required")
    if args.action == "self-test":
        self_test(args.stdio)
        return 0
    box = Mailbox(args.mailbox, args.actor)
    if args.action == "wait":
        if not 1 <= args.timeout <= 86400:
            cli.error("invalid timeout")
        with events(box.requests) as watch:
            items = box.pending() or arrival(box, watch, args.timeout)
        emit(status="pending" if items else "timeout", tasks=[i["task"] for i in items])
        return 0 if items else 2
    item = box.request(args.task)
    if args.action == "read":
        emit(task=item["task"], stage=item["stage"], prompt=item["prompt"], ref=reference(item))
    else:
        if args.ref != reference(item):
            raise ValueError("request changed")
        text = sys.stdin.buffer.read(16001).decode("utf-8")
        emit(status=box.reply(args.task, item["challenge"], text))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, AttributeError, struct.error):
        emit(status="error", reason="check Linux event support, mailbox, task and input")
        sys.exit(1)
