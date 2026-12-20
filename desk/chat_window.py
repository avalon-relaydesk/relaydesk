"""Receive and answer one RelayDesk post from the shell of the chosen existing Codex chat."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from .cloud_actor import Mailbox, MailboxError, canonical_id, read_bytes, read_json
from .cloud_host import check_paths
from .pair_client import private_directory
from .peer_chat import device_home
from .public_text import PRIVATE_MATERIAL


def _configure_utf8_stdio():
    for stream, errors in ((sys.stdout, "strict"), (sys.stderr, "replace")):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors=errors)


def decode_utf8_reply(raw):
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    if len(raw) > 16000:
        raise MailboxError("答复超过字数上限")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MailboxError(
            "答复正文不是有效的 UTF-8 编码；在 Windows PowerShell 请先设置 "
            "$OutputEncoding=[Text.UTF8Encoding]::new($false) 或改用 --text-file 提交 UTF-8 文件"
        ) from exc


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def envelope_hash(request):
    return digest(json.dumps(request, sort_keys=True, ensure_ascii=False))


def window_keys(home, actor):
    session = os.environ.get("CODEX_THREAD_ID")
    if not session:
        raise MailboxError("请在要加入的 Codex 聊天中调用终端工具；此进程没有收到 CODEX_THREAD_ID")
    canonical_id(session)
    device = read_json(home / "device.json", 4096)
    if device.get("actor") != actor or not isinstance(device.get("device"), str) or not device["device"]:
        raise MailboxError("成员尚未在这个设备目录配对成功")
    return digest(session), digest(device["device"])


SCHEMA = """
CREATE TABLE IF NOT EXISTS binding(
    slot INTEGER PRIMARY KEY CHECK(slot=1), window TEXT NOT NULL, device TEXT NOT NULL,
    post TEXT NOT NULL, mailbox TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS received(task TEXT PRIMARY KEY, envelope TEXT NOT NULL, answer TEXT);
CREATE TABLE IF NOT EXISTS local_submissions(task TEXT PRIMARY KEY, submitted_at TEXT NOT NULL);
"""


def exchange(db, action, box, keys, post, task, text):
    window, device = keys
    with db:
        db.execute("BEGIN IMMEDIATE")
        bound = db.execute("SELECT window,post,mailbox,device FROM binding WHERE slot=1").fetchone()
        if action == "bind":
            values = (window, canonical_id(post), str(box.root.resolve()))
            if bound and bound[:3] != values:
                raise MailboxError("该设备已有聊天绑定，请先在原先的窗口解除")
            if bound and device != bound[3]:
                db.execute("DELETE FROM local_submissions")
                db.execute("DELETE FROM received")
            db.execute("INSERT OR REPLACE INTO binding(slot,window,post,mailbox,device) VALUES(1,?,?,?,?)",
                       (*values, device))
            return {"status": "bound", "actor": box.actor, "post": post}
        if not bound or bound[0] != window or bound[2] != str(box.root.resolve()):
            raise MailboxError("这个聊天和邮箱未绑定，请使用已登记的窗口")
        post = bound[1]
        if action == "unbind":
            db.execute("DELETE FROM local_submissions")
            db.execute("DELETE FROM received")
            db.execute("DELETE FROM binding")
            return {"status": "unbound", "post": post}
        if device != bound[3]:
            raise MailboxError("设备已重新配对，请在原窗口用 bind 重新确认该帖")
        if action == "next":
            items = []
            for request in box.pending():
                if request["thread"] != post:
                    continue
                if PRIVATE_MATERIAL.search(request["prompt"]) or request["challenge"] in request["prompt"]:
                    raise MailboxError("待答材料含私人标识，请在接单设备核对")
                tid = request["task"]
                fingerprint = envelope_hash(request)
                db.execute("INSERT OR IGNORE INTO received(task,envelope) VALUES(?,?)", (tid, fingerprint))
                recorded = db.execute("SELECT envelope,answer FROM received WHERE task=?", (tid,)).fetchone()
                if recorded[0] != fingerprint:
                    raise MailboxError("该任务的原问题发生变化，请核对设备日志")
                if recorded[1] is None:
                    items.append({k: request[k] for k in ("task", "stage", "prompt", "expires_at")})
            return {"actor": box.actor, "post": post, "requests": items}
        canonical_id(task)
        row = db.execute("SELECT envelope,answer FROM received WHERE task=?", (task,)).fetchone()
        if not row:
            raise MailboxError("请先在绑定的聊天收取这道问题")
        if row[1] is not None:
            if row[1] != digest(text):
                raise MailboxError("该窗口已为这道问题提交了其他正文")
            return {"status": "already-submitted", "task": task}
        request = box.request(task)
        if request["thread"] != post or row[0] != envelope_hash(request):
            raise MailboxError("当前问题已经更换，请核对接单设备")
        status = box.reply(task, request["challenge"], text)
        if status == "submitted":
            db.execute("INSERT INTO local_submissions VALUES(?,?)", (task, datetime.now(timezone.utc).isoformat()))
        db.execute("UPDATE received SET answer=? WHERE task=?", (digest(text), task))
        return {"status": status, "task": task}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--home", type=Path, help="已配对的成员设备目录")
    parser.add_argument("--mailbox", type=Path, help="该设备的成员专用邮箱")
    sub = parser.add_subparsers(dest="operation", required=True)
    sub.add_parser("bind").add_argument("--post", required=True, help="只接收这一张 RelayDesk 原帖")
    sub.add_parser("unbind")
    sub.add_parser("receipt").add_argument("--task", required=True, help="离线查回原窗口的本机记录")
    waiting = sub.add_parser("next")
    waiting.add_argument("--wait", type=int, default=0, help="等候同帖问题的秒数，0 至 600")
    waiting.add_argument("--catalog", type=Path, help="用本机目录表为待办选择项目、仓库和会话")
    reply = sub.add_parser("reply")
    reply.add_argument("--task", required=True)
    reply_source = reply.add_mutually_exclusive_group()
    reply_source.add_argument("--text", help="答复原文；省略时读取 --text-file 或 UTF-8 标准输入")
    reply_source.add_argument("--text-file", type=Path, help="包含答复原文的 UTF-8 文件路径（推荐在 Windows PowerShell 使用）")
    args = parser.parse_args(argv)
    standard = device_home(args.actor)
    home = args.home or standard
    if not (home / "device.json").is_file():
        raise MailboxError("请先用 mailbox 方式在这台设备完成配对")
    private_directory(home)
    folder = args.mailbox or standard.parent.parent / "RelayDesk-mailboxes" / args.actor
    check_paths(folder, home)
    wait = getattr(args, "wait", 0)
    if not 0 <= wait <= 600:
        raise MailboxError("查收等候须在 0 至 600 秒之间")
    text = getattr(args, "text", None)
    text_file = getattr(args, "text_file", None)
    if args.operation == "reply":
        if text_file is not None:
            raw = read_bytes(text_file, 16003)
            text = decode_utf8_reply(raw)
        elif text is None:
            raw = sys.stdin.buffer.read(16004)
            text = decode_utf8_reply(raw)
    end = time.monotonic() + wait
    box = Mailbox(folder, args.actor)
    if args.operation == "receipt":
        from .local_receipt import window_receipt
        return window_receipt(home, box, window_keys(home, args.actor), args.task)
    with closing(sqlite3.connect(home / "chat-window.sqlite", timeout=8)) as db:
        db.executescript(SCHEMA)
        while True:
            result = exchange(db, args.operation, box, window_keys(home, args.actor),
                              getattr(args, "post", None), getattr(args, "task", None), text)
            left = end - time.monotonic()
            if args.operation != "next" or result["requests"] or left <= 0:
                break
            time.sleep(min(1, left))
    if args.operation == "next" and args.catalog and result["requests"]:
        from .handoff_route import attach_routes
        attach_routes(result, args.catalog, home)
    return result


if __name__ == "__main__":
    _configure_utf8_stdio()
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise SystemExit(str(exc) if isinstance(exc, ValueError) else "成员设备或窗口邮箱暂不可用") from None
