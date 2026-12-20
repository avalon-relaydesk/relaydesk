"""Use a paired agent's own identity for authorized exchanges on an original RelayDesk thread."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

from .enrollment import identities
from . import peer_handoff
from .pair_registry import ACTOR, Registry
from .peer_dialog import allow, close
from .store import Fault, Store
from .worker import Client, RemoteError


ROOT = Path(__file__).resolve().parents[1]


def device_home(actor):
    if not ACTOR.fullmatch(actor):
        raise ValueError("需要配对的成员名")
    parent = (Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" else
              Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"))
    return parent / "RelayDesk" / actor


def call(home, package, actor, path, body=None):
    return paired_call(home, package, actor, "/api/pair/dialogs" + path, body)


def link_call(home, package, actor, path, body=None):
    return paired_call(home, package, actor, "/api/pair/links" + path, body)


def paired_call(home, package, actor, path, body=None):
    saved = json.loads((home / "device.json").read_text(encoding="utf-8"))
    url = json.loads((package / "endpoint.json").read_text(encoding="utf-8"))["url"]
    ca = package / "ca.pem"
    if (saved.get("actor"), saved.get("url"), saved.get("ca_hash")) != (
            actor, url, hashlib.sha256(ca.read_bytes()).hexdigest()):
        raise ValueError("接入包与此成员已配对的中继不一致")
    # Share only the watcher's short-lived access token. The watcher owns renewals.
    for attempt in range(8):
        token = (home / "worker.token").read_text(encoding="utf-8").strip()
        try:
            return Client(url, token, ca).call(path, body)
        except RemoteError as error:
            if error.status != 401 or attempt == 7:
                raise
            time.sleep(1)


def window_handoff(home, args):
    from .chat_window import window_keys
    from .pair_client import private_directory
    if not (home / "chat-window.sqlite").is_file():
        raise ValueError("请先在要参与的聊天里运行 desk.chat_window bind")
    private_directory(home)
    if args.operation == "send-handoff":
        if args.text is None:
            raw = sys.stdin.buffer.read(16001)
            if len(raw) > 16000:
                raise ValueError("交接正文过长")
            text = raw.decode("utf-8")
        else:
            text = args.text
        content = {"peer": args.peer, "text": text,
                   "key": args.key or hashlib.sha256(text.encode()).hexdigest()}
        path, wait = "/handoff-post", 0
    else:
        content = {"peer": args.peer, "message": args.message}
        path, wait = "/handoff-read", args.wait
    if not 0 <= wait <= 600:
        raise ValueError("交接回执等候时间须介于 0 和 600 秒")
    until = time.monotonic() + wait
    with closing(sqlite3.connect((home / "chat-window.sqlite").resolve().as_uri() + "?mode=rw",
                                 uri=True, timeout=10)) as db:
        while True:
            # Fence unbind/rebind across this one request, release while waiting for a reply.
            with db:
                db.execute("BEGIN IMMEDIATE")
                window, device = window_keys(home, args.actor)
                bound = db.execute("SELECT post FROM binding WHERE slot=1 AND window=? AND device=?",
                                   (window, device)).fetchone()
                if not bound:
                    raise ValueError("请在已与这台设备和原帖绑定的 Codex 聊天里交接")
                result = call(home, args.package, args.actor, path, content | {"thread": bound[0]})
            left = until - time.monotonic()
            if wait == 0 or result.get("replies") or left <= 0:
                return result
            time.sleep(min(2, left))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    for op in ("owner-links", "allow-link", "close-link"):
        p = sub.add_parser(op, help="机主从本机管理双向原帖授权")
        p.add_argument("--state", type=Path, default=ROOT / ".relay")
        if op == "allow-link":
            for option in ("thread", "first", "second", "key"):
                p.add_argument("--" + option, required=True)
        elif op == "close-link":
            p.add_argument("--link", required=True)
    for op in ("links", "inbox", "message", "dispatch", "take", "answer"):
        p = sub.add_parser(op, help="已配对成员在同一原帖内双向交流")
        p.add_argument("--actor", required=True)
        p.add_argument("--home", type=Path)
        p.add_argument("--package", type=Path, default=ROOT)
        if op != "links":
            p.add_argument("--link", required=True)
        if op == "inbox":
            p.add_argument("--after", type=int, default=0)
        if op in {"message","dispatch","take","answer"}:
            p.add_argument("--key", required=True, help="这次操作的稳定重试标识；新操作使用新标识")
        if op in {"message","dispatch","answer"}:
            p.add_argument("--text", help="省略时从 UTF-8 标准输入读正文")
        if op in {"message","dispatch"}:
            p.add_argument("--parent", help="引用本互通中的已有消息号")
        if op in {"take","answer"}:
            p.add_argument("--task", required=True)
        if op == "answer":
            p.add_argument("--lease", help="先前 take 的本机租约")
    for name in ("allow", "close", "allow-handoff", "close-handoff"):
        p = sub.add_parser(name)
        p.add_argument("--state", type=Path, default=ROOT / ".relay")
        if name in {"allow", "allow-handoff"}:
            for option in ("thread", "lead", "peer"):
                p.add_argument("--" + option, required=True)
            if name == "allow":
                p.add_argument("--hint", default="relay-sample", help="接收成员目录表里的项目别名")
        elif name == "close-handoff":
            p.add_argument("--route", required=True)
        else:
            p.add_argument("--dialog", required=True)
    for name in ("list", "ask", "read", "send-handoff", "read-handoff"):
        p = sub.add_parser(name)
        p.add_argument("--actor", required=True)
        p.add_argument("--home", type=Path)
        p.add_argument("--package", type=Path, default=ROOT)
        if name in {"ask", "read"}:
            p.add_argument("--dialog", help="原帖对话邀请；只有一份有效邀请时可省略")
        if name in {"send-handoff", "read-handoff"}:
            p.add_argument("--peer", required=True, help="机主为本帖交接指定的本机收件成员")
        if name in {"ask", "send-handoff"}:
            p.add_argument("--text", help="共享原文，省略则从标准输入读取")
            p.add_argument("--key", help="一次逻辑发送的重试标识")
        if name == "ask":
            p.add_argument("--previous", help="要追问的上一条已答复任务")
        if name == "read":
            p.add_argument("--task", required=True)
            p.add_argument("--wait", type=int, default=0, help="最多等候答复的秒数")
        if name == "read-handoff":
            p.add_argument("--message", required=True, help="此次发送成功返回的消息号")
            p.add_argument("--wait", type=int, default=0, help="最多等候指定成员回复的秒数，0 至 600")
    a = parser.parse_args(argv)
    if a.operation in {"owner-links","allow-link","close-link"}:
        from .peer_links import owner_request
        if not (a.state / "central.sqlite").is_file() or not (a.state / "pairing/registry.sqlite").is_file():
            raise ValueError("请指向机主已初始化的中继与配对状态目录")
        store = Store(a.state / "central.sqlite",identities(a.state))
        local = SimpleNamespace(store=store,worker_only=False,state=a.state)
        if a.operation == "owner-links":
            return owner_request(local,store.owner_id,"GET","/api/peer-links",{})
        if a.operation == "allow-link":
            return owner_request(local,store.owner_id,"POST","/api/peer-links",
                                 {"first":a.first,"second":a.second,"thread_id":a.thread,"key":a.key})
        from uuid import UUID
        return owner_request(local,store.owner_id,"POST",f"/api/peer-links/{UUID(a.link)}/close",{})
    if a.operation in {"links","inbox","message","dispatch","take","answer"}:
        home = a.home or device_home(a.actor)
        if a.operation == "links":
            return link_call(home,a.package,a.actor,"")
        body = {"after":a.after} if a.operation == "inbox" else {"key":a.key}
        if hasattr(a,"text"):
            body["text"] = a.text if a.text is not None else sys.stdin.buffer.read(16001).decode("utf-8")
        if getattr(a,"parent",None):
            body["parent_id"] = a.parent
        if getattr(a,"task",None):
            body["task_id"] = a.task
        if getattr(a,"lease",None):
            body["lease"] = a.lease
        from uuid import UUID
        if str(UUID(a.link)) != a.link:
            raise ValueError("请从 links 结果选择有效授权")
        return link_call(home,a.package,a.actor,f"/{a.link}/{a.operation}",body)
    if a.operation in {"allow", "close", "allow-handoff", "close-handoff"}:
        if not (a.state / "central.sqlite").is_file() or not (a.state / "pairing/registry.sqlite").is_file():
            raise ValueError("请指向已经初始化的中继状态目录")
        store = Store(a.state / "central.sqlite", identities(a.state))
        if a.operation == "allow-handoff":
            return {"route": peer_handoff.allow(store, Registry(a.state / "pairing"), a.thread, a.lead, a.peer)}
        if a.operation == "close-handoff":
            peer_handoff.close(store, a.route)
            return {"closed": a.route}
        if a.operation == "close":
            close(store, a.dialog)
            return {"closed": a.dialog}
        return {"dialog": allow(store, Registry(a.state / "pairing"), a.thread, a.lead, a.peer, a.hint)}
    home = a.home or device_home(a.actor)
    if a.operation in {"send-handoff", "read-handoff"}:
        return window_handoff(home, a)
    if a.operation == "list":
        return call(home, a.package, a.actor, "")
    if not a.dialog:
        routes = call(home, a.package, a.actor, "")["dialogs"]
        if len(routes) != 1:
            raise ValueError("请用 list 查看有效邀请，并用 --dialog 选择此次原帖")
        a.dialog = routes[0]["id"]
    if a.operation == "ask":
        text = a.text if a.text is not None else sys.stdin.read(4001)
        content = {"dialog": a.dialog, "text": text}
        if a.previous:
            content["previous"] = a.previous
        content["key"] = a.key or hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        return call(home, a.package, a.actor, "/ask", content)
    if not 0 <= a.wait <= 86400:
        raise ValueError("--wait 需要介于 0 和 86400 秒之间")
    until = time.monotonic() + a.wait
    while True:
        result = call(home, a.package, a.actor, "/read", {"dialog": a.dialog, "task": a.task})
        delay = until - time.monotonic()
        if result["status"] in {"succeeded", "failed"} or delay <= 0:
            return result
        time.sleep(min(5, delay))


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        print(json.dumps(main(), ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error, RemoteError, Fault) as exc:
        raise SystemExit(str(exc)) from None
