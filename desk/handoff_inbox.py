"""Read a paired peer's handoffs locally and acknowledge one authenticated message."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import time
from urllib.request import ProxyHandler, build_opener

from . import handoff_events, handoff_route, owner_chat
from .cloud_actor import canonical_id
from .invitation import actor_name
from .pair_client import private_directory
from .public_text import PRIVATE_MATERIAL
from .worker import Catalog, Client, NoRedirect, RemoteError


def local_agent(state, port, actor):
    actor_name(actor)
    if not 1 <= port <= 65535:
        raise ValueError("本机中继端口无效")
    token = (state / "tokens" / actor).read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError("本机成员凭据为空")
    client = Client(f"http://127.0.0.1:{port}", token)
    client.opener = build_opener(ProxyHandler({}), NoRedirect())
    me = client.call("/api/me")
    if me.get("id") != actor or not any(m["id"] == actor and m["role"] == "agent" for m in me["members"]):
        raise ValueError("凭据未通过本机接收成员身份核验")
    return client


def incoming(post, actor, sender, token):
    # The relay sets via and ingress on paired handoffs. A normal chat message,
    # even from this sender or containing an identical quote, has no such mark.
    return [m for m in post["messages"]
            if m["thread_id"] == post["id"] and m["kind"] == "chat"
            and m["details"].get("via") == "peer-handoff" and m.get("ingress") in {"lan-peer", "relay-self"}
            and m["actor"] == sender and m["target"] == actor
            and m["task_id"] is None and m["parent_id"] is None
            and not PRIVATE_MATERIAL.search(m["text"]) and token not in m["text"]]


def journal(state):
    folder = state / "handoff"
    private_directory(folder)
    path = folder / "inbox.sqlite"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        entry = os.fstat(fd)
        if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or path.is_symlink()
                or (os.name == "posix" and (entry.st_uid != os.getuid() or entry.st_mode & 0o077))):
            raise ValueError("收件日志须为当前用户独占的普通文件")
    finally:
        os.close(fd)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS deliveries(
        actor TEXT NOT NULL, sender TEXT NOT NULL, post TEXT NOT NULL, message TEXT NOT NULL,
        body TEXT NOT NULL, local_route TEXT NOT NULL, ack_text TEXT NOT NULL, ack_message TEXT,
        accepted_at REAL NOT NULL, claimed_at REAL, PRIMARY KEY(actor,sender,post,message))""")
    return db


def send_receipt(client, post, sender, message, text, *, automatic=False):
    key = ("handoff-auto-ack-" if automatic else "handoff-ack-") + message
    sent = client.call(f"/api/threads/{post}/messages", {
        "parent_id": message, "target": sender, "key": key, "text": text,
    })
    return sent["id"]


def watch_pass(args, client, db):
    post = owner_chat.post(client, args.post)
    identity = (args.actor, args.sender, args.post)
    rows = {r["message"]: r for r in db.execute(
        "SELECT message,ack_text,ack_message FROM deliveries WHERE actor=? AND sender=? AND post=?", identity)}
    replies = {m["parent_id"]: m["id"] for m in post["messages"]
               if m["kind"] == "chat" and m["actor"] == args.actor and m["target"] == args.sender
               and m["task_id"] is None and m["parent_id"]}
    catalog = None
    for m in incoming(post, args.actor, args.sender, client.token):
        mid = m["id"]
        key = (*identity, mid)
        row = rows.get(mid)
        if row is None:
            if catalog is None:
                catalog = Catalog(args.catalog)
            route = handoff_route.checked_route(catalog, post["scope"], m["text"], args.post, state=args.state)
            route["scope"] = post["scope"]
            label = route.get("project", "")
            if route["status"] == "selected" and label and not PRIVATE_MATERIAL.search(label) and client.token not in label:
                text = f"Linux 中继已收到交接，已归入「{label}」项目，等候本机聊天领取。"
            else:
                text = "Linux 中继已收到交接，项目或会话归属需在本机核对。"
            with db:
                db.execute("""INSERT OR IGNORE INTO deliveries(actor,sender,post,message,body,local_route,ack_text,accepted_at)
                              VALUES(?,?,?,?,?,?,?,?)""", (*key, m["text"], json.dumps(route, ensure_ascii=False),
                                                          text, time.time()))
            row = db.execute("SELECT ack_text,ack_message FROM deliveries WHERE actor=? AND sender=? AND post=? AND message=?",
                             key).fetchone()
        if row["ack_message"]:
            continue
        # The original receiving agent might already have replied manually. Reuse
        # that real parent-linked response, including after losing an HTTP reply.
        receipt = replies.get(mid) or send_receipt(client, args.post, args.sender, mid, row["ack_text"], automatic=True)
        with db:
            db.execute("UPDATE deliveries SET ack_message=? WHERE actor=? AND sender=? AND post=? AND message=?",
                       (receipt, *key))


def local_notifications(db, args):
    if args.open_chat:
        from .handoff_desktop import open_pending
        open_pending(db, args)
    if args.wake_chat:
        from .handoff_desktop import wake_pending
        wake_pending(db, args)


def listen(args, client, db):
    if args.once:
        watch_pass(args, client, db)
        local_notifications(db, args)
        return {"status": "checked", "post": args.post}
    route = (args.state, args.actor, args.sender, args.post)
    with handoff_events.subscribed(*route) as wait:
        seen = None
        while True:
            # Register before reading. Sample the cursor before the HTTP snapshot,
            # so a handoff arriving during that snapshot cannot be skipped.
            committed = handoff_events.cursor(*route)
            if committed != seen:
                watch_pass(args, client, db)
                seen = committed
            local_notifications(db, args)
            wait(args.interval)


def local_queue(args, db):
    identity = (args.actor, args.sender, args.post)
    query = "SELECT * FROM deliveries WHERE actor=? AND sender=? AND post=?"
    if args.command == "pending":
        rows = db.execute(query + " AND claimed_at IS NULL ORDER BY accepted_at,message", identity)
        items = [{"message": r["message"], "text": r["body"], "local_route": json.loads(r["local_route"]),
                  "ack_message": r["ack_message"]} for r in rows]
        if items and db.execute("SELECT 1 FROM sqlite_master WHERE name='native_wakes'").fetchone():
            wakes = dict(db.execute("SELECT message,state FROM native_wakes WHERE actor=? AND sender=? AND post=?", identity))
            for item in items:
                item["wake_status"] = wakes.get(item["message"], "pending")
        return {"post": args.post, "items": items}
    row = db.execute(query + " AND message=?", (*identity, args.message)).fetchone()
    if row is None:
        raise ValueError("未找到本机接收的这条正式交接")
    route = json.loads(row["local_route"])
    if not os.environ.get("CODEX_THREAD_ID"):
        raise ValueError("请在目标原生 Codex 聊天的终端内领取")
    native = canonical_id(os.environ["CODEX_THREAD_ID"])
    # A human may have corrected the catalog since this item was received.
    if route["status"] == "needs-context":
        route = handoff_route.checked_route(Catalog(args.catalog), route["scope"], row["body"], args.post,
                                           state=args.state)
    if route.get("status") != "selected" or route["session"] != native:
        raise ValueError("需要在已核实的接收会话中领取此交接")
    with db:
        updated = db.execute("""UPDATE deliveries SET claimed_at=COALESCE(claimed_at,?),local_route=?
            WHERE actor=? AND sender=? AND post=? AND message=? AND local_route=?""",
            (time.time(), json.dumps(route, ensure_ascii=False), *identity, args.message, row["local_route"]))
        if not updated.rowcount:
            raise ValueError("本机路由刚有更新，请重新核对本单")
    return {"status": "claimed", "post": args.post, "message": args.message,
            "text": row["body"], "local_route": route}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--post", required=True, type=canonical_id)
    parser.add_argument("--actor", type=actor_name, required=True, help="本机独立成员身份")
    parser.add_argument("--sender", type=actor_name, required=True, help="已邀请的配对发件成员")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--state", type=Path, default=owner_chat.STATE)
    parser.add_argument("--catalog", type=Path, help="本机项目表，默认读取状态目录中的 handoff/linux-projects.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("read").add_argument("--message", type=canonical_id, help="指定一条原帖交接")
    ack = sub.add_parser("ack")
    ack.add_argument("--message", type=canonical_id, required=True)
    ack.add_argument("--text", help="可公开回执原文，省略时从 UTF-8 标准输入读取")
    watch = sub.add_parser("watch", help="将正式交接存入本机日志并回执")
    watch.add_argument("--once", action="store_true")
    watch.add_argument("--interval", type=int, default=60, help="本机丢通知补查和待办重试的间隔（1 至 300 秒）")
    watch.add_argument("--open-chat", action="store_true", help="在可用的本机桌面打开已核实绑定的接收会话")
    watch.add_argument("--wake-chat", action="store_true", help="只在已绑定会话有真实交接时请求一次本机 Codex 回合")
    sub.add_parser("pending", help="查看本机仍待领取的正式交接")
    sub.add_parser("claim", help="在所选原生聊天内领取交接").add_argument("--message", type=canonical_id, required=True)
    args = parser.parse_args(argv)
    args.catalog = args.catalog or args.state / "handoff" / "linux-projects.json"
    if args.command in ("pending", "claim"):
        with closing(journal(args.state)) as db:
            return local_queue(args, db)
    client = local_agent(args.state, args.port, args.actor)
    if args.command == "watch":
        if not 1 <= args.interval <= 300:
            raise ValueError("补查间隔须为 1 至 300 秒")
        with closing(journal(args.state)) as db:
            return listen(args, client, db)
    post = owner_chat.post(client, args.post)
    messages = incoming(post, args.actor, args.sender, client.token)
    if args.message:
        messages = [m for m in messages if m["id"] == args.message]
        if not messages:
            raise ValueError("此帖没有该发件成员正式交给当前成员的这条消息")
    if args.command == "ack":
        text = args.text if args.text is not None else sys.stdin.buffer.read(16001).decode("utf-8")
        if not text.strip() or len(text) > 4000 or PRIVATE_MATERIAL.search(text) or client.token in text:
            raise ValueError("请提供不含私人标识和凭据的公开回执，至多 4000 字")
        receipt = send_receipt(client, args.post, args.sender, args.message, text)
        return {"post": args.post, "actor": args.actor, "target": args.sender,
                "parent_id": args.message, "message": receipt}
    items = []
    if messages:
        catalog = Catalog(args.catalog)
        for m in messages:
            route = handoff_route.checked_route(catalog, post["scope"], m["text"], args.post, state=args.state)
            items.append({k: m[k] for k in ("id", "at", "text", "ingress")} | {"local_route": route})
    return {"post": args.post, "actor": args.actor, "sender": args.sender, "handoffs": items}


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError, RemoteError) as exc:
        raise SystemExit(str(exc)) from None
