"""Read and participate in one RelayDesk post from the owner's current local Codex chat."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.request import ProxyHandler, build_opener

from .cloud_actor import canonical_id
from .codex_reader import CodexOutcomeUnknown, CodexReadError, _rpc
from .pair_client import private_directory
from .owner import installation_owner
from .public_text import PRIVATE_MATERIAL
from .store import PRIVATE
from .worker import Client, NoRedirect, RemoteError


STATE = Path(__file__).resolve().parents[1] / ".relay"

MEMBER = r"[a-z][a-z0-9_-]{0,63}"
MSG = r"[0-9a-f-]{36}"
SEP = r"(?:\s*[:：,，]\s*|\s+)"
PREFIX = r"(?:在\s*)?原帖\s*"
COMMANDS = (
    ("say", rf"(?:发(?:到|回)\s*原帖|{PREFIX}(?:说|发言))"),
    ("say", rf"{PREFIX}对\s*(?P<to>{MEMBER})\s*说"),
    ("say", rf"(?:在\s*)?(?:原帖\s*)?回复\s*(?:原帖\s*)?(?:消息\s*)?(?P<parent>{MSG})"),
    ("ask", rf"(?:{PREFIX})?(?:提问|问)\s*(?P<to>{MEMBER})"),
    ("ask", rf"(?:{PREFIX})?追问\s*(?P<to>{MEMBER})\s+(?P<parent>{MSG})"),
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def journal(state):
    folder = state / "owner-chats"
    private_directory(folder)
    db = sqlite3.connect(folder / "bindings.sqlite", timeout=15)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS bindings(chat TEXT PRIMARY KEY, thread TEXT NOT NULL, port INTEGER NOT NULL,
                                            bound_at REAL NOT NULL);
    """)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if "bound_at" not in {r[1] for r in db.execute("PRAGMA table_info(bindings)")}:
            db.execute("ALTER TABLE bindings ADD COLUMN bound_at REAL")
            db.execute("UPDATE bindings SET bound_at=?", (time.time(),))
    return db


def local_client(state, port):
    if not 1 <= port <= 65535:
        raise ValueError("机主端口须为 1 至 65535")
    owner = installation_owner(state)
    token = (state / "tokens" / owner).read_text(encoding="utf-8").strip()
    client = Client(f"http://127.0.0.1:{port}", token)
    client.opener = build_opener(ProxyHandler({}), NoRedirect())
    me = client.call("/api/me")
    if me.get("id") != owner or not any(m["id"] == owner and m["role"] == "user" for m in me.get("members", [])):
        raise ValueError("本机凭据未通过机主身份核验")
    client.owner_actor = owner
    return client


def post(client, thread):
    result = client.call("/api/threads/" + thread)
    if result.get("id") != thread:
        raise ValueError("读取的原帖与当前窗口绑定不符")
    return result


def latest_user_message(native):
    # One read-only call, one turn. Some desktop builds do not support thread/items/read.
    params = {"threadId": native, "sortDirection": "desc", "limit": 1, "itemsView": "full"}
    page = _rpc(Path.cwd(), "thread/turns/list", params).get("result", {}).get("data", [])
    if not isinstance(page, list) or len(page) != 1:
        raise ValueError("无法从当前 Codex 窗口核实用户发言。可在中继本机的 RelayDesk 网页打开原帖。")
    turn = page[0]
    items = [m for m in turn.get("items", []) if m.get("type") == "userMessage"]
    if not items or not isinstance(items[-1].get("id"), str):
        raise ValueError("当前 Codex 回合没有可核实的用户发言。可通过中继本机的 RelayDesk 网页参加。")
    item = items[-1]
    content = item.get("content", [])
    if len(content) != 1 or content[0].get("type") != "text" or not isinstance(content[0].get("text"), str):
        raise ValueError("请单独发送一条纯文字的原帖指令")
    stamp = item.get("startedAtMs")
    at = stamp / 1000 if type(stamp) in (int, float) else turn.get("startedAt")
    if type(at) not in (int, float) or not turn.get("id") or not item["id"]:
        raise ValueError("无法确认这条用户消息的原生时间或标识。可通过中继本机的原帖网页发言。")
    return turn["id"], item["id"], at, content[0]["text"]


def parse_message(raw):
    for operation, prefix in COMMANDS:
        match = re.fullmatch(prefix + SEP + r"(?P<text>.+)", raw.strip(), re.DOTALL)
        if match:
            fields = match.groupdict()
            return operation, fields.get("to"), fields.get("parent"), fields["text"]
    raise ValueError("请用一条独立消息明确目的地，例如“发到原帖：正文”或“在原帖问 dot：问题”")


def read(state, chat, client, thread, after, limit, wait):
    if not 1 <= limit <= 200 or not 0 <= wait <= 300:
        raise ValueError("读取数量应为 1 至 200，等待应为 0 至 300 秒")
    if after:
        canonical_id(after)
    end = time.monotonic() + wait
    while True:
        current = post(client, thread)
        messages = [m for m in current["messages"] if m["kind"] not in PRIVATE]
        if after:
            ids = [m["id"] for m in messages]
            if after not in ids:
                raise ValueError("游标不属于此帖的共享消息")
            messages = messages[ids.index(after) + 1:]
        selected = messages[:limit] if after else messages[-limit:]
        left = end - time.monotonic()
        if selected or left <= 0:
            break
        time.sleep(min(2, left))
    # The relay commits this receipt atomically with the post, even if the HTTP acknowledgement is lost.
    path = "/api/threads/" + thread
    uri = (state / "central.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as relay_db:
        rows = relay_db.execute("SELECT result FROM receipts WHERE actor=? AND key GLOB ? AND path IN (?,?)",
                                (client.owner_actor, "owner-chat-" + chat + "-*", path + "/messages", path + "/tasks"))
        sent = {result.get("message_id", result["id"]) for result in (json.loads(row[0]) for row in rows)}
    visible = []
    for message in selected:
        item = {k: message[k] for k in ("id", "actor", "target", "kind", "at", "parent_id", "task_id")}
        item["text"] = PRIVATE_MATERIAL.sub("〔私有信息〕", message["text"]).replace(client.token, "〔私有信息〕")
        if item["id"] in sent:
            item["via"] = "owner-codex-chat"
        visible.append(item)
    return {"thread": thread, "title": current["title"], "messages": visible,
            "cursor": visible[-1]["id"] if visible else after, "more": len(selected) < len(messages)}


def publish(chat, client, thread, args, message, bound_at, expected):
    turn_id, item_id, at, raw = message
    if at <= bound_at or not expected.strip() or raw.strip() != expected.strip():
        raise ValueError("发送时须给出本次机主完整指令，并与绑定后当前原生用户消息逐字核对")
    op, target, parent, text = parse_message(raw)
    if ((args.operation != "send" and args.operation != op) or (args.to and args.to != target)
            or (args.reply_to and args.reply_to != parent)):
        raise ValueError("要求的操作、接收者或引用与机主当前原话不符")
    if not text.strip() or len(text) > 8000:
        raise ValueError("请提供 1 至 8000 字可共享的机主正文")
    if PRIVATE_MATERIAL.search(text) or client.token in text:
        raise ValueError("正文含私人标识、路径或凭据，请仅发送可在原帖共享的内容")
    path = "/api/threads/" + thread
    if op == "ask":
        body = {"goal": text, "mode": "question", "action": "inspect", "version": "owner-chat-v1",
                "target": target, "hint": "relay-sample", "acceptance": "请在原帖以自己的身份回答。"}
        route = "/tasks"
    else:
        body = {"text": text}
        if target:
            body["target"] = target
        route = "/messages"
    if parent:
        body["parent_id"] = canonical_id(parent)
        if not any(m["id"] == parent and m["kind"] not in PRIVATE for m in post(client, thread)["messages"]):
            raise ValueError("引用应指向当前原帖的一条共享消息")
        if op == "ask":
            body["quote_parent"] = True
    body["key"] = "owner-chat-" + chat + "-" + digest([turn_id, item_id])
    result = client.call(path + route, body)
    receipt = result["message_id"] if op == "ask" else result["id"]
    response = {"thread": thread, "actor": client.owner_actor, "via": "owner-codex-chat", "message": receipt}
    if op == "ask":
        response["task"] = result["id"]
    return response


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=STATE)
    sub = parser.add_subparsers(dest="operation", required=True)
    sub.add_parser("check-source")
    bind = sub.add_parser("bind")
    bind.add_argument("--thread", required=True)
    bind.add_argument("--port", type=int, default=8765)
    sub.add_parser("unbind").add_argument("--thread", required=True)
    view = sub.add_parser("read")
    view.add_argument("--after")
    view.add_argument("--limit", type=int, default=30)
    view.add_argument("--wait", type=int, default=0)
    for op in ("send", "say", "ask"):
        cmd = sub.add_parser(op)
        cmd.add_argument("--to")
        cmd.add_argument("--reply-to", help="本帖被引用的消息 UUID")
    args = parser.parse_args(argv)
    native = os.environ.get("CODEX_THREAD_ID")
    if not native:
        raise ValueError("请在需要参加原帖的本机 Codex 窗口运行，当前进程缺少 CODEX_THREAD_ID")
    canonical_id(native)
    if args.operation == "check-source":
        latest_user_message(native)
        return {"source": "current-codex-user-message", "readable": True}
    chat = digest(["owner-chat", native])
    if not (args.state / "identities.json").is_file():
        raise ValueError("请在机主中继上指定已有的状态目录")
    owner = installation_owner(args.state)
    if not (args.state / "tokens" / owner).is_file():
        raise ValueError("请在机主中继上指定已有的状态目录")
    if args.operation in {"send", "say", "ask"}:
        expected = sys.stdin.read(9001)
        if not expected.strip() or len(expected) > 9000:
            raise ValueError("请在标准输入提供本次机主明确要求发到原帖的完整指令")
        message = latest_user_message(native)
    with closing(journal(args.state)) as db, db:
        if args.operation != "read":
            db.execute("BEGIN IMMEDIATE")
        binding = db.execute("SELECT thread,port,bound_at FROM bindings WHERE chat=?", (chat,)).fetchone()
        if args.operation == "bind":
            thread = canonical_id(args.thread)
            if binding and (binding["thread"], binding["port"]) != (thread, args.port):
                raise ValueError("此窗口已绑定其他原帖，请先用 unbind 明确解除原绑定")
            current = post(local_client(args.state, args.port), thread)
            db.execute("INSERT OR IGNORE INTO bindings VALUES(?,?,?,?)", (chat, thread, args.port, time.time()))
            return {"bound": thread, "title": current["title"], "actor": owner}
        if not binding:
            raise ValueError("当前聊天窗口尚未绑定原帖")
        thread, port, bound_at = binding
        if args.operation == "unbind":
            if canonical_id(args.thread) != thread:
                raise ValueError("要解除的原帖与当前窗口不一致")
            db.execute("DELETE FROM bindings WHERE chat=?", (chat,))
            return {"unbound": thread}
        client = local_client(args.state, port)
        if args.operation == "read":
            result = read(args.state, chat, client, thread, args.after, args.limit, args.wait)
            unchanged = db.execute("SELECT 1 FROM bindings WHERE chat=? AND thread=? AND bound_at=?",
                                   (chat, thread, bound_at)).fetchone()
            if not unchanged:
                raise ValueError("等候期间窗口绑定发生变更，请重新读取当前原帖")
            return result
        return publish(chat, client, thread, args, message, bound_at, expected)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (OSError, ValueError, RemoteError, CodexReadError, CodexOutcomeUnknown, sqlite3.Error) as exc:
        raise SystemExit(str(exc)) from None
